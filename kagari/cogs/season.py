"""/season — the most popular anime of a season (winter, spring, summer or fall), as cards."""

from datetime import datetime
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from kagari.embeds import FORMAT_LABELS, STATUS_LABELS, display_title, parse_color
from kagari.textutil import truncate

SEASONS = ("WINTER", "SPRING", "SUMMER", "FALL")
SEASON_NAMES = {"WINTER": "Winter", "SPRING": "Spring", "SUMMER": "Summer", "FALL": "Fall"}
SEASON_EMOJI = {"WINTER": "❄️", "SPRING": "🌸", "SUMMER": "☀️", "FALL": "🍂"}
SEASON_CHOICES = [
    app_commands.Choice(name="Winter (Jan-Mar)", value="WINTER"),
    app_commands.Choice(name="Spring (Apr-Jun)", value="SPRING"),
    app_commands.Choice(name="Summer (Jul-Sep)", value="SUMMER"),
    app_commands.Choice(name="Fall (Oct-Dec)", value="FALL"),
]
MONTH_NAMES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MIN_YEAR, MAX_YEAR = 1940, 2100
MAX_SHOWN = 25  # AniList is asked for the 50 most popular (one request); 25 are shown
SORT_NAMES = {"POPULARITY": "popularity", "SCORE": "score"}
CARDS_PER_PAGE = 5  # one embed per card; Discord allows 10 embeds per message
VIEW_TIMEOUT = 600  # seconds; shorter than the 15 minutes Discord allows for editing the message

Show = dict[str, Any]


def season_of(month: int) -> str:
    """AniList's seasons: winter is January to March, spring April to June, and so on."""
    return SEASONS[(month - 1) // 3]


def pick_shows(shows: list[Show], limit: int = MAX_SHOWN, sort: str = "POPULARITY") -> list[Show]:
    """The top `limit` shows, best first, by popularity or by score.

    By score, shows with no score yet go last, and equal scores are ordered by popularity.
    """
    if sort == "SCORE":

        def key(s: Show) -> tuple[int, int]:
            return (-(s.get("averageScore") or 0), -(s.get("popularity") or 0))
    else:

        def key(s: Show) -> tuple[int, int]:
            return (-(s.get("popularity") or 0), 0)

    return sorted(shows, key=key)[:limit]


def _start_text(media: Show) -> Optional[str]:
    date = media.get("startDate") or {}
    year, month, day = date.get("year"), date.get("month"), date.get("day")
    if not year:
        return None
    if not month or not 1 <= month <= 12:
        return str(year)
    if not day:
        return f"{MONTH_NAMES[month - 1]} {year}"
    return f"{MONTH_NAMES[month - 1]} {day}, {year}"


def detail_lines(media: Show, score_note: str = "") -> list[str]:
    """The card's facts: format and episodes, status and start date, score and genres.

    `score_note` goes after the score (the watchlist adds " on AniList" to tell it from yours).
    """
    lines: list[str] = []
    fmt = media.get("format")
    show_type = FORMAT_LABELS.get(fmt, fmt.replace("_", " ").title()) if fmt else None
    episodes = media.get("episodes")
    episode_text = f"{episodes} ep{'' if episodes == 1 else 's'}" if episodes else None
    parts = [p for p in (show_type, episode_text) if p]
    if parts:
        lines.append("📺 " + " · ".join(parts))

    status = media.get("status")
    start = _start_text(media)
    when = []
    if status:
        when.append(STATUS_LABELS.get(status, status.replace("_", " ").title()))
    if start:
        when.append(f"{'starts' if status == 'NOT_YET_RELEASED' else 'started'} {start}")
    if when:
        lines.append("🗓️ " + " · ".join(when))

    extras = []
    if media.get("averageScore"):
        extras.append(f"⭐ {media['averageScore'] / 10:.1f}/10{score_note}")
    genres = [g for g in (media.get("genres") or []) if g][:3]
    if genres:
        extras.append(", ".join(genres))
    if extras:
        lines.append(" · ".join(extras))
    return lines


def build_card(media: Show, rank: int, sort: str = "POPULARITY") -> discord.Embed:
    """One show as a card: cover, title, rank, format and episodes, status, score and genres."""
    cover = media.get("coverImage") or {}
    embed = discord.Embed(
        title=truncate(display_title(media.get("title")), 256),
        url=media.get("siteUrl") or None,
        color=parse_color(cover.get("color")),
    )
    if cover.get("large"):
        embed.set_thumbnail(url=cover["large"])

    lines = [f"🏅 **#{rank}** by {SORT_NAMES.get(sort, 'popularity')}", *detail_lines(media)]
    embed.description = "\n".join(lines)
    return embed


def page_count(total: int) -> int:
    return max(1, -(-total // CARDS_PER_PAGE))


class SeasonView(discord.ui.View):
    """The cards, a page at a time, with Previous / Next and Sort buttons for whoever asked.

    `pool` is everything AniList returned; the view picks the top shows from it, and picks
    again (no new request) when the Sort button switches between popularity and score.
    """

    def __init__(
        self,
        owner_id: int,
        pool: list[Show],
        *,
        season: str,
        year: int,
        found: Optional[int] = None,
        sort: str = "POPULARITY",
    ):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.sort = sort if sort in SORT_NAMES else "POPULARITY"
        self.owner_id = owner_id
        self.pool = pool
        self.shows = pick_shows(pool, sort=self.sort)
        self.season = season
        self.year = year
        self.found = len(pool) if found is None else found
        self.page = 0
        self.pages = page_count(len(self.shows))
        self.message: Optional[discord.Message] = None
        if self.pages == 1:  # nothing to page through: keep only the Sort button
            for button in (self.previous_page, self.indicator, self.next_page):
                self.remove_item(button)
        self._sync_buttons()

    # ---- what is shown

    def content(self) -> str:
        name = f"{SEASON_NAMES[self.season]} {self.year}"
        by = SORT_NAMES.get(self.sort, "popularity")
        return (
            f"{SEASON_EMOJI[self.season]} **{name}** · top {len(self.shows)} by {by}"
            f" · page {self.page + 1}/{self.pages}\n"
            f"-# TV, TV Short, movies, OVA and ONA. Ranked by AniList {by} among the "
            f"{self.found} most popular shows of the season. Data from AniList."
        )

    def embeds(self) -> list[discord.Embed]:
        start = self.page * CARDS_PER_PAGE
        chunk = self.shows[start : start + CARDS_PER_PAGE]
        return [build_card(show, start + i + 1, self.sort) for i, show in enumerate(chunk)]

    def payload(self) -> dict[str, Any]:
        return {"content": self.content(), "embeds": self.embeds(), "view": self}

    def _sync_buttons(self) -> None:
        self.sort_button.label = f"Sort: {SORT_NAMES[self.sort].title()}"
        self.previous_page.disabled = self.page <= 0
        self.next_page.disabled = self.page >= self.pages - 1
        self.indicator.label = f"{self.page + 1} / {self.pages}"

    # ---- interaction

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "These buttons belong to whoever ran /season. Run it yourself to page through!",
                ephemeral=True,
            )
            return False
        return True

    async def _go(self, interaction: discord.Interaction, step: int) -> None:
        self.page = min(max(self.page + step, 0), self.pages - 1)
        self._sync_buttons()
        await interaction.response.edit_message(**self.payload())

    @discord.ui.button(label="Previous", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, -1)

    @discord.ui.button(label="1 / 1", style=discord.ButtonStyle.secondary, disabled=True)
    async def indicator(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()  # disabled, so never pressed; here for completeness

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.primary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, 1)

    @discord.ui.button(emoji="↕️", style=discord.ButtonStyle.success)
    async def sort_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.sort = "SCORE" if self.sort == "POPULARITY" else "POPULARITY"
        self.shows = pick_shows(self.pool, sort=self.sort)
        self.page = 0  # the order changed, so start again from the top
        self._sync_buttons()
        await interaction.response.edit_message(**self.payload())

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


def empty_message(season: str, year: int) -> str:
    return (
        f"{SEASON_EMOJI[season]} **{SEASON_NAMES[season]} {year}**\n"
        "Nothing found for that season.\n-# Data from AniList."
    )


class SeasonCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    def _now(self) -> datetime:
        return datetime.now(self.bot.settings.timezone)

    @app_commands.command(
        name="season",
        description="See the top anime of a season (default: this one)",
    )
    @app_commands.describe(
        season="Winter, spring, summer or fall (default: the current season)",
        year=f"The year, {MIN_YEAR} to {MAX_YEAR} (default: this year)",
    )
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def season(
        self,
        interaction: discord.Interaction,
        season: Optional[str] = None,
        year: Optional[app_commands.Range[int, MIN_YEAR, MAX_YEAR]] = None,
    ):
        await interaction.response.defer()
        now = self._now()
        which = season if season in SEASONS else season_of(now.month)
        chosen_year = year or now.year
        found = await self.bot.anilist.season(which, chosen_year)

        if not found:
            await interaction.followup.send(empty_message(which, chosen_year))
            return

        view = SeasonView(interaction.user.id, found, season=which, year=chosen_year)
        payload = view.payload()
        if len(view.shows) < 2:
            payload.pop("view")  # one show: nothing to page through or sort
        view.message = await interaction.followup.send(**payload, wait=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SeasonCog(bot))

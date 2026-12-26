"""/top — the ten best anime by score, popularity or what is trending, as cards."""

import logging
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from kagari.anilist import TOP_FORMATS, TOP_MIN_POPULARITY, AniListError
from kagari.cogs.recommend import GENRE_CHOICES
from kagari.cogs.season import detail_lines
from kagari.embeds import FORMAT_LABELS, display_title, parse_color
from kagari.errors import describe_error
from kagari.textutil import truncate

log = logging.getLogger(__name__)

SORTS = ("SCORE", "POPULARITY", "TRENDING")  # the order the Sort button cycles through
SORT_NAMES = {"SCORE": "score", "POPULARITY": "popularity", "TRENDING": "trending"}
RANK_LINES = {
    "SCORE": "by score",
    "POPULARITY": "by popularity",
    "TRENDING": "trending now",
}
FORMAT_CHOICES = [
    app_commands.Choice(name=FORMAT_LABELS[f], value=f) for f in TOP_FORMATS
]  # TV, Movie, OVA, ONA
CARDS_PER_PAGE = 5  # one embed per card; Discord allows 10 embeds per message
VIEW_TIMEOUT = 600  # seconds; shorter than the 15 minutes Discord allows for editing the message

Show = dict[str, Any]


def page_count(total: int) -> int:
    return max(1, -(-total // CARDS_PER_PAGE))


def next_sort(sort: str) -> str:
    return SORTS[(SORTS.index(sort) + 1) % len(SORTS)] if sort in SORTS else SORTS[0]


def build_card(media: Show, rank: int, sort: str) -> discord.Embed:
    """One show as a card: cover, title, rank, format and episodes, status, score and genres."""
    cover = media.get("coverImage") or {}
    embed = discord.Embed(
        title=truncate(display_title(media.get("title")), 256),
        url=media.get("siteUrl") or None,
        color=parse_color(cover.get("color")),
    )
    if cover.get("large"):
        embed.set_thumbnail(url=cover["large"])
    rank_line = f"🏅 **#{rank}** {RANK_LINES.get(sort, RANK_LINES['SCORE'])}"
    embed.description = "\n".join([rank_line, *detail_lines(media)])
    return embed


def filter_text(genre: Optional[str], fmt: Optional[str]) -> str:
    """The chosen filters for the heading, e.g. "Action · Movie" (empty when there are none)."""
    parts = [genre, FORMAT_LABELS.get(fmt or "", fmt)]
    return " · ".join(p for p in parts if p)


class TopView(discord.ui.View):
    """The ten shows, five cards a page, with Previous / Next and a Sort button for whoever asked.

    Each order is its own request to AniList (made when the button first reaches it, and
    remembered after that), so the three orders never share one list.
    """

    def __init__(
        self,
        anilist,
        owner_id: int,
        shows: list[Show],
        *,
        sort: str = "SCORE",
        genre: Optional[str] = None,
        fmt: Optional[str] = None,
    ):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.anilist = anilist
        self.owner_id = owner_id
        self.sort = sort if sort in SORTS else SORTS[0]
        self.genre = genre
        self.fmt = fmt
        self.lists: dict[str, list[Show]] = {self.sort: shows}
        self.page = 0
        self.message: Optional[discord.Message] = None
        self.busy = False
        self._sync_buttons()

    @property
    def shows(self) -> list[Show]:
        return self.lists[self.sort]

    @property
    def pages(self) -> int:
        return page_count(len(self.shows))

    # ---- what is shown

    def content(self) -> str:
        heading = f"🏆 **Top {len(self.shows)} by {SORT_NAMES[self.sort]}**"
        if self.sort == "TRENDING":
            heading = f"🔥 **Top {len(self.shows)} trending**"
        filters = filter_text(self.genre, self.fmt)
        if filters:
            heading += f" · {filters}"
        if self.pages > 1:
            heading += f" · page {self.page + 1}/{self.pages}"
        notes = {
            "SCORE": f"Shows with at least {TOP_MIN_POPULARITY:,} fans on AniList, so a few "
            "votes cannot put a show on top.",
            "POPULARITY": "Popularity is how many AniList users have the show on their lists.",
            "TRENDING": "Trending is what AniList users are watching and rating right now.",
        }
        return f"{heading}\n-# {notes[self.sort]} Data from AniList."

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

    async def _fetch(self, sort: str) -> list[Show]:
        """The top shows in one order (the one place the list is asked for, so /nsfw top can
        ask for its own)."""
        return await self.anilist.top(sort, genre=self.genre, format=self.fmt)

    # ---- interaction

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "These buttons belong to whoever ran /top. Run it yourself to see the rankings!",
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
        if self.busy:  # a second press while the first order is still loading
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()
            sort = next_sort(self.sort)
            if sort not in self.lists:
                try:
                    self.lists[sort] = await self._fetch(sort)
                except AniListError as exc:
                    await interaction.followup.send(
                        describe_error(exc) or "I couldn't load that ranking.", ephemeral=True
                    )
                    return
            self.sort = sort
            self.page = 0  # the order changed, so start again from the top
            self._sync_buttons()
            await interaction.edit_original_response(**self.payload())
        finally:
            self.busy = False

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


def empty_message(genre: Optional[str], fmt: Optional[str]) -> str:
    filters = filter_text(genre, fmt)
    where = f" for **{discord.utils.escape_markdown(filters)}**" if filters else ""
    return (
        f"I couldn't find any anime{where}. Try a different genre or format.\n-# Data from AniList."
    )


class TopCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(
        name="top",
        description="See the top anime by score, popularity or trending, in a genre or format",
    )
    @app_commands.describe(
        genre="Only anime of this genre",
        fmt="Only this kind of anime: TV, Movie, OVA or ONA",
    )
    @app_commands.choices(genre=GENRE_CHOICES, fmt=FORMAT_CHOICES)
    @app_commands.rename(fmt="format")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def top(
        self,
        interaction: discord.Interaction,
        genre: Optional[str] = None,
        fmt: Optional[str] = None,
    ):
        await interaction.response.defer()
        shows = await self.bot.anilist.top("SCORE", genre=genre, format=fmt)
        if not shows:
            await interaction.followup.send(empty_message(genre, fmt))
            return
        view = TopView(self.bot.anilist, interaction.user.id, shows, genre=genre, fmt=fmt)
        view.message = await interaction.followup.send(**view.payload(), wait=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TopCog(bot))

"""/studio — an animation studio and the shows it is the main studio of, as cards."""

import asyncio
import logging
import random
import time
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown

from kagari.anilist import AniListError, AniListNotFound
from kagari.catalog import normalize
from kagari.cogs.lookup import search_choice
from kagari.cogs.season import detail_lines
from kagari.embeds import FORMAT_LABELS, build_media_embed, display_title, parse_color
from kagari.errors import describe_error
from kagari.textutil import truncate

log = logging.getLogger(__name__)

CARDS_PER_PAGE = 5  # one embed per card; Discord allows 10 embeds per message
MAX_MENU_OPTIONS = 25  # Discord's limit for one dropdown
VIEW_TIMEOUT = 600  # seconds; shorter than the 15 minutes Discord allows for editing the message
SORT_ORDER = ("POPULARITY", "SCORE", "NEWEST")
SORT_BUTTON_LABELS = {"POPULARITY": "Popularity", "SCORE": "Score", "NEWEST": "Newest"}
SORT_PHRASES = {"POPULARITY": "popularity", "SCORE": "score", "NEWEST": "release date"}

SUGGESTION_COUNT = 25  # Discord shows at most 25 suggestions
POOL_PAGES = 3  # pages of 50 of the most favourited studios (producers among them are dropped)
POOL_SIZE = 100  # studios kept to pick the random suggestions from
POOL_MAX_AGE = 86400  # seconds before the studio list is fetched again
POOL_RETRY_AFTER = 300  # seconds to wait before trying again after AniList failed
SUGGESTION_TIMEOUT = 2.5  # Discord gives bots 3 seconds to answer an autocomplete
# Well-known studios, used for the suggestions only when AniList's list could not be loaded.
FALLBACK_STUDIOS = (
    "MAPPA", "Kyoto Animation", "ufotable", "Madhouse", "Bones", "Wit Studio", "A-1 Pictures",
    "CloverWorks", "Studio Ghibli", "Sunrise", "TRIGGER", "Production I.G", "Toei Animation",
    "J.C.STAFF", "P.A.WORKS", "Shaft", "Studio Pierrot", "Silver Link.", "Lerche",
    "David Production", "Science SARU", "Studio Deen", "OLM", "Brain's Base", "Doga Kobo",
    "Kinema Citrus", "TMS Entertainment", "Bandai Namco Pictures", "Gainax", "Studio Colorido",
)  # fmt: skip

Json = dict[str, Any]


# ---------------------------------------------------------------- finding the right studio


def _match_tier(query: str, studio: Json) -> int:
    """0: the name is what was typed. 1: every typed word is a word of the name. 2: the rest."""
    name = normalize(studio.get("name") or "")
    if name == query:
        return 0
    words = query.split()
    if words and all(w in set(name.split()) for w in words):
        return 1
    return 2


def rank_matches(query: str, studios: list[Json]) -> list[Json]:
    """Best match first: closest name, then the most favourited, then AniList's own order."""
    wanted = normalize(query)
    ordered = sorted(
        enumerate(studios),
        key=lambda pair: (_match_tier(wanted, pair[1]), -(pair[1].get("favourites") or 0), pair[0]),
    )
    seen: set[int] = set()
    result = []
    for _, studio in ordered:
        if studio["id"] in seen:
            continue
        seen.add(studio["id"])
        result.append(studio)
    return result[:MAX_MENU_OPTIONS]


def not_found_message(query: str) -> str:
    safe = discord.utils.escape_mentions(discord.utils.escape_markdown(truncate(query, 80)))
    return (
        f"I couldn't find an animation studio matching **{safe}**. "
        "Try another spelling, or just the main part of the name."
    )


# ---------------------------------------------------------------- the cards


def page_count(total: int) -> int:
    return max(1, -(-total // CARDS_PER_PAGE))


def build_card(media: Json, rank: int, sort: str = "POPULARITY") -> discord.Embed:
    """One show as a card: cover, title, rank, format and episodes, status, score and genres."""
    cover = media.get("coverImage") or {}
    embed = discord.Embed(
        title=truncate(display_title(media.get("title")), 256),
        url=media.get("siteUrl") or None,
        color=parse_color(cover.get("color")),
    )
    if cover.get("large"):
        embed.set_thumbnail(url=cover["large"])
    lines = [f"🏅 **#{rank}** by {SORT_PHRASES.get(sort, 'popularity')}", *detail_lines(media)]
    embed.description = "\n".join(lines)
    return embed


def show_option_description(media: Json) -> Optional[str]:
    """Format and year, for the dropdown that opens a show."""
    parts = []
    fmt = media.get("format")
    if fmt:
        parts.append(FORMAT_LABELS.get(fmt, fmt.replace("_", " ").title()))
    year = (media.get("startDate") or {}).get("year")
    if year:
        parts.append(str(year))
    return " · ".join(parts) or None


# ---------------------------------------------------------------- the controls


class MatchSelect(discord.ui.Select):
    def __init__(self, matches: list[Json]):
        options = [
            discord.SelectOption(
                label=truncate(s["name"], 100),
                value=str(s["id"]),
                description=f"❤️ {s['favourites']:,} favourites" if s.get("favourites") else None,
            )
            for s in matches
        ]
        super().__init__(
            placeholder=f"Other matches ({len(options)}): pick a studio",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view.pick_studio(interaction, int(self.values[0]))


class ShowSelect(discord.ui.Select):
    """The shows on the page being looked at; picking one opens its full /anime card."""

    def __init__(self, shows: list[Json]):
        options = [
            discord.SelectOption(
                label=truncate(display_title(s.get("title")), 100) or "Unknown title",
                value=str(s["id"]),
                description=show_option_description(s),
            )
            for s in shows
        ]
        super().__init__(
            placeholder="Open a show on this page for its full card",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view.open_show(interaction, int(self.values[0]))


class PageButton(discord.ui.Button):
    def __init__(self, step: int, *, disabled: bool):
        super().__init__(
            label="Previous" if step < 0 else "Next",
            emoji="◀️" if step < 0 else "▶️",
            style=discord.ButtonStyle.secondary if step < 0 else discord.ButtonStyle.primary,
            disabled=disabled,
        )
        self.step = step

    async def callback(self, interaction: discord.Interaction):
        await self.view.go(interaction, self.step)


class SortButton(discord.ui.Button):
    def __init__(self, sort: str):
        super().__init__(
            label=f"Sort: {SORT_BUTTON_LABELS[sort]}",
            emoji="↕️",
            style=discord.ButtonStyle.success,
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view.switch_sort(interaction)


class StudioView(discord.ui.View):
    """A studio's shows as cards, a page at a time, for whoever ran the command.

    Previous / Next page through them, Sort cycles popularity, score and newest (AniList picks
    the top 25 for each order), a dropdown opens one of the page's shows in full, and another
    lists the other studios the typed name matched. Only the person who ran the command can use
    the controls.
    """

    adult = False  # /nsfw studio's view asks for adult and Ecchi shows instead

    def __init__(self, cog: "StudioCog", owner_id: int, matches: list[Json], studio: Json):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.owner_id = owner_id
        self.matches = matches
        self.sort = "POPULARITY"
        self.message: Optional[discord.Message] = None
        self.busy = False
        self.page = 0
        self._show(studio)

    # ---- what is shown

    def _show(self, studio: Json) -> None:
        self.studio = studio
        self.shows: list[Json] = studio.get("shows") or []
        self.pages = page_count(len(self.shows))
        self.page = min(self.page, self.pages - 1)
        self._rebuild()

    def page_shows(self) -> list[Json]:
        start = self.page * CARDS_PER_PAGE
        return self.shows[start : start + CARDS_PER_PAGE]

    def _rebuild(self) -> None:
        self.clear_items()
        if self.pages > 1:
            self.add_item(PageButton(-1, disabled=self.page <= 0))
            indicator = discord.ui.Button(
                label=f"{self.page + 1} / {self.pages}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
            )
            self.add_item(indicator)
            self.add_item(PageButton(1, disabled=self.page >= self.pages - 1))
        if len(self.shows) > 1:  # one show has no other order
            self.add_item(SortButton(self.sort))
        if self.shows:
            self.add_item(ShowSelect(self.page_shows()))
        others = sorted(
            (m for m in self.matches if m["id"] != self.studio["id"]),
            key=lambda m: -(m.get("favourites") or 0),
        )
        if others:  # the dropdown holds 25 at most, so the most favourited come first
            self.add_item(MatchSelect(others[:MAX_MENU_OPTIONS]))

    FACTS = "TV, TV Short, movies, OVA and ONA where it is the main studio."

    def content(self) -> str:
        studio = self.studio
        name = escape_markdown(truncate(studio["name"], 150))
        if not self.shows:
            return (
                f"🎬 **{name}**\n"
                "No TV, movie, OVA or ONA shows found with this studio as the main studio.\n"
                "-# Data from AniList."
            )
        by = SORT_PHRASES[self.sort]
        facts = self.FACTS
        favourites = studio.get("favourites")
        if isinstance(favourites, int) and favourites > 0:
            facts += f" ❤️ {favourites:,} favourites."
        return (
            f"🎬 **{name}** · top {len(self.shows)} by {by} · page {self.page + 1}/{self.pages}\n"
            f"-# {facts} Data from AniList."
        )

    def embeds(self) -> list[discord.Embed]:
        start = self.page * CARDS_PER_PAGE
        return [build_card(s, start + i + 1, self.sort) for i, s in enumerate(self.page_shows())]

    @property
    def has_controls(self) -> bool:
        return bool(self.children)

    def payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"content": self.content(), "embeds": self.embeds()}
        if self.has_controls:
            payload["view"] = self
        return payload

    # ---- interaction

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "These controls belong to whoever ran /studio. Run it yourself to explore!",
                ephemeral=True,
            )
            return False
        return True

    async def go(self, interaction: discord.Interaction, step: int) -> None:
        self.page = min(max(self.page + step, 0), self.pages - 1)
        self._rebuild()
        await interaction.response.edit_message(**self.payload())

    async def _load(self, interaction: discord.Interaction, studio_id: int, sort: str):
        """The studio in that order, or None (after telling the person) when AniList fails."""
        try:
            if self.adult:
                return await self.cog.bot.anilist.get_studio(studio_id, sort, adult=True)
            return await self.cog.bot.anilist.get_studio(studio_id, sort)
        except AniListError as exc:
            await interaction.followup.send(
                describe_error(exc) or "I couldn't load that studio.", ephemeral=True
            )
            return None

    async def switch_sort(self, interaction: discord.Interaction) -> None:
        if self.busy:
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()
            sort = SORT_ORDER[(SORT_ORDER.index(self.sort) + 1) % len(SORT_ORDER)]
            studio = await self._load(interaction, self.studio["id"], sort)
            if studio is None:
                return
            self.sort, self.page = sort, 0  # the order changed, so start again from the top
            self._show(studio)
            await interaction.edit_original_response(**self.payload())
        finally:
            self.busy = False

    async def pick_studio(self, interaction: discord.Interaction, studio_id: int) -> None:
        if self.busy:
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()
            studio = await self._load(interaction, studio_id, self.sort)
            if studio is None:
                return
            self.page = 0
            self._show(studio)
            await interaction.edit_original_response(**self.payload())
        finally:
            self.busy = False

    async def open_show(self, interaction: discord.Interaction, media_id: int) -> None:
        """The show's full /anime card, sent privately so the studio's cards stay in place."""
        if self.busy:
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()
            try:
                embed, view = await self.cog.render_show(media_id, interaction.user.id)
            except AniListError as exc:
                await interaction.followup.send(
                    describe_error(exc) or "I couldn't load that show.", ephemeral=True
                )
                return
            kwargs: dict[str, Any] = {"embed": embed, "ephemeral": True, "wait": True}
            if view is not None:
                kwargs["view"] = view
            sent = await interaction.followup.send(**kwargs)
            if view is not None:
                view.message = sent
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


# ---------------------------------------------------------------- the command


class StudioCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._pool: list[str] = []  # names of well-known studios, most favourited first
        self._pool_loaded = 0.0
        self._pool_retry_at = 0.0
        self._pool_task: Optional[asyncio.Future] = None

    # ---- suggestions

    async def _load_pool(self) -> None:
        """Fetch the most favourited animation studios and keep their names."""
        names: list[str] = []
        seen: set[str] = set()
        for page in range(1, POOL_PAGES + 1):
            studios, more = await self.bot.anilist.popular_studios(page)
            for studio in studios:
                name = studio["name"].strip()
                if name.casefold() not in seen:
                    seen.add(name.casefold())
                    names.append(name)
            if not more:
                break
        if names:
            self._pool = names[:POOL_SIZE]
            self._pool_loaded = time.monotonic()

    def _pool_finished(self, task: asyncio.Future) -> None:
        if not task.cancelled() and task.exception() is not None:
            self._pool_retry_at = time.monotonic() + POOL_RETRY_AFTER

    async def _studio_names(self) -> list[str]:
        """Names to suggest: AniList's most favourited studios, or a built-in list without them.

        Fetching takes a few requests, so it runs once a day, and only waits up to
        SUGGESTION_TIMEOUT seconds for the answer. Giving up only stops *waiting*: the fetch
        keeps running, so the next keystroke is served from the finished list.
        """
        now = time.monotonic()
        if self._pool and now - self._pool_loaded < POOL_MAX_AGE:
            return self._pool
        if self._pool_task is None or self._pool_task.done():
            if now >= self._pool_retry_at:
                self._pool_task = asyncio.ensure_future(self._load_pool())
                self._pool_task.add_done_callback(self._pool_finished)
        if self._pool_task is not None and not self._pool_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._pool_task), SUGGESTION_TIMEOUT)
            except asyncio.TimeoutError:
                log.warning("The studio list was not ready in time for the suggestions")
            except AniListError as exc:
                log.warning("Could not load the studio list: %s: %s", type(exc).__name__, exc)
        return self._pool or list(FALLBACK_STUDIOS)

    async def suggest(self, current: str) -> list[app_commands.Choice[str]]:
        """Up to 25 studios. Before anything is typed they are picked at random every time;
        after that they are the known studios that contain what was typed."""
        text = current.strip()
        wanted = normalize(text)
        if text and not wanted:  # only symbols: nothing can match
            return [search_choice(text)]
        names = await self._studio_names()
        if not wanted:
            picks = random.sample(names, min(SUGGESTION_COUNT, len(names)))
        else:
            hits = [n for n in names if wanted in normalize(n)]
            # names starting with the typed text first, then the most favourited (list order)
            hits.sort(key=lambda n: not normalize(n).startswith(wanted))
            picks = hits[:SUGGESTION_COUNT]
        choices = [app_commands.Choice(name=truncate(n, 100), value=n[:100]) for n in picks]
        if wanted and len(choices) < SUGGESTION_COUNT:
            if not any(normalize(n) == wanted for n in picks):
                # a studio that is not on the list can still be searched for by what was typed
                choices.append(search_choice(text))
        return choices

    async def render_show(self, media_id: int, viewer_id: int):
        """The same card /anime shows (with series info and its dropdown) when that is available."""
        media = await self.bot.anilist.get_by_id(media_id)
        lookup = self.bot.get_cog("LookupCog")
        if lookup is not None:
            return await lookup.render(media, viewer_id)
        return build_media_embed(media), None

    @app_commands.command(
        name="studio", description="Look up an animation studio and the shows it made"
    )
    @app_commands.describe(name="The studio's name: pick one from the suggestions or type it")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def studio(self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 100]):
        query = name.strip()
        if not normalize(query):
            await interaction.response.send_message("Please type a studio's name.", ephemeral=True)
            return
        await interaction.response.defer()

        matches = rank_matches(query, await self.bot.anilist.search_studios(query))
        studio = None
        if matches:
            try:
                studio = await self.bot.anilist.get_studio(matches[0]["id"], "POPULARITY")
            except AniListNotFound:
                studio = None
        if studio is None:
            await interaction.followup.send(
                not_found_message(query), allowed_mentions=discord.AllowedMentions.none()
            )
            return

        view = StudioView(self, interaction.user.id, matches, studio)
        sent = await interaction.followup.send(
            **view.payload(), allowed_mentions=discord.AllowedMentions.none(), wait=True
        )
        if view.has_controls:
            view.message = sent

    @studio.autocomplete("name")
    async def studio_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self.suggest(current)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(StudioCog(bot))

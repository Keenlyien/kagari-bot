"""/nsfw — hentai and ecchi anime: look one up, get a random pick, the top lists and studios.

Only loaded when the bot's owner sets ENABLE_NSFW=true, and only works in age-restricted
channels. Discord hides an age-restricted command in other channels already; every command and
button checks the channel again anyway, so it never depends on that alone.

"Hentai" is what AniList flags as adult. "Ecchi" is the Ecchi genre of shows AniList does not flag
as adult. The ordinary commands never show either (they filter adult titles out), so this cog is
the only door to them.
"""

import asyncio
import logging
import random
import re
import time
from functools import partial
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from kagari.adult import can_show_adult
from kagari.anilist import (
    NSFW_KINDS,
    NSFW_MIN_POPULARITY,
    NSFW_POOL_LIMIT,
    AniListError,
    AniListNotFound,
    is_nsfw_media,
)
from kagari.catalog import normalize
from kagari.cogs.lookup import (
    MAX_CHOICES,
    MIN_AUTOCOMPLETE_CHARS,
    MIN_AUTOCOMPLETE_DIGITS,
    media_choice,
    search_choice,
)
from kagari.cogs.studio import ShowSelect, StudioView, not_found_message, rank_matches
from kagari.cogs.top import CARDS_PER_PAGE, SORT_NAMES, TopView
from kagari.embeds import build_media_embed
from kagari.errors import describe_error
from kagari.showcontrols import ShowControls
from kagari.showlabels import safe
from kagari.textutil import truncate

log = logging.getLogger(__name__)

NOT_HERE = (
    "🔞 `/nsfw` only works in an age-restricted channel. It does not work in direct messages or "
    "in ordinary channels. Ask a server admin for an age-restricted channel "
    "(Channel settings → Age-Restricted Channel)."
)
KIND_LABELS = {"HENTAI": "Hentai", "ECCHI": "Ecchi", "BOTH": "Hentai and ecchi"}
CONTENT_CHOICES = [
    app_commands.Choice(name="Hentai and ecchi", value="BOTH"),
    app_commands.Choice(name="Hentai only", value="HENTAI"),
    app_commands.Choice(name="Ecchi only", value="ECCHI"),
]
MAX_TRIES = 8  # random picks tried before giving up (a pick may repeat or have vanished)
POOL_MAX_AGE = 3600  # seconds a pool's size is remembered
AUTOCOMPLETE_TIMEOUT = 2.5  # Discord gives bots 3 seconds to answer an autocomplete
POPULAR_MAX_AGE = 3600  # seconds the popular titles of an empty suggestion box are kept
POPULAR_RETRY_AFTER = 60  # seconds to wait before asking AniList for them again after a failure
VIEW_TIMEOUT = 600  # seconds; shorter than the 15 minutes Discord allows for editing the message
_ID_RE = re.compile(r"id:(\d{1,9})")
# Well-known studios of adult anime, offered as suggestions (AniList is searched for the rest).
STUDIO_SUGGESTIONS = (
    "Queen Bee", "Pink Pineapple", "Bunny Walker", "Lune Pictures", "Mary Jane",
    "Collaboration Works", "Studio Fantasia", "Nur", "Majin", "T-Rex", "Seven",
    "Himajin Planning", "Digital Works", "Milky", "Green Bunny", "Pixy",
)  # fmt: skip

Json = dict[str, Any]


def studio_search_terms(query: str) -> list[str]:
    """What to search AniList for, in order: the text as typed, then other spellings of the same
    name. AniList's search matches whole words, so "Bunnywalker" does not find "Bunny Walker":
    the built-in suggestion with the same letters is tried, and so is the name without spaces."""
    terms = [query]
    squashed = normalize(query).replace(" ", "")
    extra = [n for n in STUDIO_SUGGESTIONS if normalize(n).replace(" ", "") == squashed]
    if " " in query.strip():
        extra.append(squashed)
    for term in extra:
        if all(
            term.casefold() != seen.strip().casefold() for seen in terms
        ):  # AniList ignores case
            terms.append(term)
    return terms


def kind_text(content: Optional[str]) -> str:
    return KIND_LABELS.get(content or "BOTH", KIND_LABELS["BOTH"])


# ---------------------------------------------------------------- one show, with its buttons


class AnotherButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Another one", emoji="🎲", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        await self.view.another(interaction)


class ShowView(ShowControls, discord.ui.View):
    """The controls under one show: add it to the watchlist, ask for episode messages and, for
    /nsfw recommend, roll another. Only the person who ran the command can use them."""

    adult = True  # the watchlist and notify entries it makes are marked adult

    def __init__(
        self,
        cog: "NsfwCog",
        owner_id: int,
        media: Json,
        *,
        content: Optional[str] = None,
        seen: Optional[set[int]] = None,
    ):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.owner_id = owner_id
        self.media = media
        self.content = content  # set for /nsfw recommend: the kind of show to roll again
        self.seen = seen if seen is not None else set()
        self.message: Optional[discord.Message] = None
        self.busy = False
        self._rebuild()

    def _rebuild(self) -> None:
        self.clear_items()
        self.add_controls()
        if self.content is not None:
            self.add_item(AnotherButton())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "These controls belong to whoever ran /nsfw. Run it yourself to use them.",
                ephemeral=True,
            )
            return False
        if not can_show_adult(self.cog.bot.settings, interaction):
            await interaction.response.send_message(NOT_HERE, ephemeral=True)
            return False
        return True

    async def another(self, interaction: discord.Interaction) -> None:
        if self.busy:  # a second press while the first pick is still loading
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()
            try:
                media, total = await self.cog.next_pick(self.content or "BOTH", self.seen)
            except AniListError as exc:
                await interaction.followup.send(
                    describe_error(exc) or "I couldn't load another one.", ephemeral=True
                )
                return
            if media is None:
                for child in self.children:
                    if isinstance(child, AnotherButton):
                        child.disabled = True
                await interaction.edit_original_response(
                    content="That's everything I found.", view=self
                )
                return
            self.seen.add(media["id"])
            self.media = media
            self._rebuild()
            await interaction.edit_original_response(
                content=None, embed=self.cog.pick_embed(media, self.content, total), view=self
            )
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


async def open_card(view, interaction: discord.Interaction, media_id: int) -> None:
    """A show's full card with its buttons, sent privately so the list stays where it is."""
    if view.busy:
        await interaction.response.defer()
        return
    view.busy = True
    try:
        await interaction.response.defer()
        try:
            embed, show_view = await view.cog.render_show(media_id, interaction.user.id)
        except AniListError as exc:
            await interaction.followup.send(
                describe_error(exc) or "I couldn't load that show.", ephemeral=True
            )
            return
        sent = await interaction.followup.send(
            embed=embed, view=show_view, ephemeral=True, wait=True
        )
        show_view.message = sent
    finally:
        view.busy = False


# ---------------------------------------------------------------- top and studio lists


class NsfwTopView(TopView):
    """/top's cards and buttons for the adult and Ecchi top lists, plus a dropdown that opens one
    show of the page in full (with the watchlist and notify controls)."""

    def __init__(
        self, cog: "NsfwCog", owner_id: int, shows: list[Json], *, kind: str, sort: str = "SCORE"
    ):
        self.cog = cog  # set first: the parent's constructor already builds the controls
        self.kind = kind
        super().__init__(cog.bot.anilist, owner_id, shows, sort=sort)

    def content(self) -> str:
        if self.sort == "TRENDING":
            heading = f"🔥 **Top {len(self.shows)} trending**"
        else:
            heading = f"🏆 **Top {len(self.shows)} by {SORT_NAMES[self.sort]}**"
        heading += f" · {kind_text(self.kind)}"
        if self.pages > 1:
            heading += f" · page {self.page + 1}/{self.pages}"
        notes = {
            "SCORE": f"Shows with at least {NSFW_MIN_POPULARITY:,} fans on AniList, so a few "
            "votes cannot put a show on top.",
            "POPULARITY": "Popularity is how many AniList users have the show on their lists.",
            "TRENDING": "Trending is what AniList users are watching and rating right now.",
        }
        return f"{heading}\n-# {notes[self.sort]} Data from AniList."

    async def _fetch(self, sort: str) -> list[Json]:
        return await self.anilist.nsfw_top(sort, self.kind)

    def _sync_buttons(self) -> None:
        super()._sync_buttons()
        for child in list(self.children):
            if isinstance(child, ShowSelect):
                self.remove_item(child)
        start = self.page * CARDS_PER_PAGE
        chunk = self.shows[start : start + CARDS_PER_PAGE]
        if chunk:
            self.add_item(ShowSelect(chunk))

    async def open_show(self, interaction: discord.Interaction, media_id: int) -> None:
        await open_card(self, interaction, media_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "These buttons belong to whoever ran /nsfw top. Run it yourself to see the "
                "rankings!",
                ephemeral=True,
            )
            return False
        if not can_show_adult(self.cog.bot.settings, interaction):
            await interaction.response.send_message(NOT_HERE, ephemeral=True)
            return False
        return True


class NsfwStudioView(StudioView):
    """/studio's cards and buttons, asking for the studio's adult and Ecchi shows."""

    adult = True
    FACTS = (
        "Adult and Ecchi TV, TV Short, movies, OVA and ONA, whether the studio is the main one "
        "or a producer."
    )

    def content(self) -> str:
        if not self.shows:
            name = discord.utils.escape_markdown(truncate(self.studio["name"], 150))
            return (
                f"🎬 **{name}**\n"
                "No adult or Ecchi TV, movie, OVA or ONA shows found for this studio.\n"
                "-# Data from AniList."
            )
        return super().content()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "These controls belong to whoever ran /nsfw studio. Run it yourself to explore!",
                ephemeral=True,
            )
            return False
        if not can_show_adult(self.cog.bot.settings, interaction):
            await interaction.response.send_message(NOT_HERE, ephemeral=True)
            return False
        return True


# ---------------------------------------------------------------- the command


class NsfwCog(
    commands.GroupCog,
    name="nsfw",
    description="Hentai and ecchi anime (age-restricted channels only)",
    group_nsfw=True,
):
    def __init__(self, bot):
        super().__init__()  # required by discord.py for a cog that is a command group
        self.bot = bot
        self._sizes: dict[str, tuple[float, int]] = {}  # kind -> (when asked, shows in its pool)
        # Suggestion requests still running, by lower-cased text (see _fetch_suggestions).
        self._suggestions: dict[str, asyncio.Future] = {}
        # The popular titles an empty box suggests (see _popular_titles).
        self._popular: list[Json] = []
        self._popular_loaded = 0.0
        self._popular_retry_at = 0.0
        self._popular_task: Optional[asyncio.Future] = None

    # ---- shared

    async def _guard(self, interaction: discord.Interaction) -> bool:
        """True when the command may run here. Otherwise the person has been told why not."""
        if can_show_adult(self.bot.settings, interaction):
            return True
        await interaction.response.send_message(NOT_HERE, ephemeral=True)
        return False

    async def render_show(self, media_id: int, viewer_id: int):
        """A show's embed and its controls (the /studio list and the top list use this too)."""
        media = await self.bot.anilist.get_by_id(media_id, allow_adult=True)
        return build_media_embed(media), ShowView(self, viewer_id, media)

    @staticmethod
    def pick_embed(media: Json, content: Optional[str], total: Optional[int]) -> discord.Embed:
        footer = f"Data from AniList · {kind_text(content)}"
        if total:
            footer += f" · {total:,} possible {'pick' if total == 1 else 'picks'}"
        return build_media_embed(media, header="🎲 Random pick", footer=footer)

    # ---- anime

    async def _fetch_suggestions(self, text: str) -> list[Json]:
        """Ask AniList for suggestions, giving up on *waiting* after AUTOCOMPLETE_TIMEOUT seconds
        (the request keeps running, so the next keystroke is served from its answer)."""
        key = text.casefold()
        task = self._suggestions.get(key)
        if task is None:
            task = asyncio.ensure_future(self.bot.anilist.nsfw_autocomplete(text))
            self._suggestions[key] = task
            task.add_done_callback(partial(self._suggestion_finished, key))
        return await asyncio.wait_for(asyncio.shield(task), AUTOCOMPLETE_TIMEOUT)

    def _suggestion_finished(self, key: str, task: asyncio.Future) -> None:
        if self._suggestions.get(key) is task:
            del self._suggestions[key]
        if not task.cancelled():
            task.exception()  # marks it as seen, so a failure nobody waited for is not noise

    async def _load_popular(self) -> None:
        self._popular = await self.bot.anilist.nsfw_popular()
        self._popular_loaded = time.monotonic()

    def _popular_finished(self, task: asyncio.Future) -> None:
        if not task.cancelled() and task.exception() is not None:
            self._popular_retry_at = time.monotonic() + POPULAR_RETRY_AFTER

    async def _popular_titles(self) -> list[Json]:
        """The popular hentai and ecchi titles an empty box picks from, kept for an hour.

        Only waits up to AUTOCOMPLETE_TIMEOUT seconds for AniList. Giving up only stops *waiting*:
        the request keeps running, so the next time the box is opened it is served from the answer.
        After a failure AniList is left alone for a minute.
        """
        now = time.monotonic()
        if self._popular and now - self._popular_loaded < POPULAR_MAX_AGE:
            return self._popular
        if self._popular_task is None or self._popular_task.done():
            if now >= self._popular_retry_at:
                self._popular_task = asyncio.ensure_future(self._load_popular())
                self._popular_task.add_done_callback(self._popular_finished)
        if self._popular_task is not None and not self._popular_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._popular_task), AUTOCOMPLETE_TIMEOUT)
            except asyncio.TimeoutError:
                log.warning("The popular /nsfw titles were not ready in time for the suggestions")
            except AniListError as exc:
                log.warning("Could not load the popular /nsfw titles: %s", exc)
        return self._popular

    async def suggest(self, current: str) -> list[app_commands.Choice[str]]:
        text = current.strip()
        if not text:  # nothing typed yet: popular titles to pick from, different every time
            popular = await self._popular_titles()
            picks = random.sample(popular, min(MAX_CHOICES, len(popular)))
            return [choice for choice in map(media_choice, picks) if choice is not None]
        minimum = MIN_AUTOCOMPLETE_DIGITS if normalize(text).isdigit() else MIN_AUTOCOMPLETE_CHARS
        if len(text) < minimum or not normalize(text):
            return []
        try:
            results = await self._fetch_suggestions(text)
        except asyncio.TimeoutError:
            log.warning("NSFW autocomplete for %r timed out", text)
            results = []
        except AniListError as exc:
            log.warning("NSFW autocomplete for %r failed: %s: %s", text, type(exc).__name__, exc)
            results = []
        choices = [choice for choice in map(media_choice, results) if choice is not None]
        return choices or [search_choice(text)]

    async def resolve(self, text: str) -> Json:
        """The adult or Ecchi show a typed title or an autocomplete value ("id:123") stands for.

        Raises AniListNotFound when there is none, or when the show is neither (those belong to
        /anime).
        """
        match = _ID_RE.fullmatch(text)
        if match:
            media = await self.bot.anilist.get_by_id(int(match.group(1)), allow_adult=True)
        else:
            found = await self.bot.anilist.nsfw_autocomplete(text)
            if not found:
                raise AniListNotFound(text)
            media = await self.bot.anilist.get_by_id(found[0]["id"], allow_adult=True)
        if not is_nsfw_media(media):
            raise AniListNotFound(text)
        return media

    @app_commands.command(name="anime", description="Look up a hentai or ecchi anime")
    @app_commands.describe(title="Start typing a title, then pick a match from the list")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def anime(self, interaction: discord.Interaction, title: app_commands.Range[str, 1, 100]):
        if not await self._guard(interaction):
            return
        query = title.strip()
        if not query:
            await interaction.response.send_message("Please type an anime title.", ephemeral=True)
            return
        await interaction.response.defer()
        try:
            media = await self.resolve(query)
        except AniListNotFound:
            await interaction.followup.send(
                f"I couldn't find a hentai or ecchi anime matching **{safe(title)}**. Try another "
                "spelling, or pick one of the suggestions as you type. Other shows are under "
                "`/anime`.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        view = ShowView(self, interaction.user.id, media)
        view.message = await interaction.followup.send(
            embed=build_media_embed(media), view=view, wait=True
        )

    @anime.autocomplete("title")
    async def anime_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not can_show_adult(self.bot.settings, interaction):
            return []
        return await self.suggest(current)

    # ---- recommend

    async def _pool_size(self, kind: str) -> int:
        """How many shows of one kind a random pick may be drawn from (remembered for an hour)."""
        known = self._sizes.get(kind)
        now = time.monotonic()
        if known is not None and now - known[0] < POOL_MAX_AGE:
            return known[1]
        media, total = await self.bot.anilist.nsfw_pick_at(kind, 0)
        size = min(total, NSFW_POOL_LIMIT) if total > 0 else (1 if media is not None else 0)
        self._sizes[kind] = (now, size)
        return size

    async def next_pick(self, content: str, seen: set[int]) -> tuple[Optional[Json], int]:
        """A random show (full AniList data) of the chosen kind that is not in `seen`, and how many
        shows could have been picked. (None, ...) means nothing new was found.

        Each kind is a pool of its most popular shows (NSFW_POOL_LIMIT at most). With both kinds
        the pools are weighted by size, so every show of the two is equally likely.
        """
        kinds = NSFW_KINDS if content not in NSFW_KINDS else (content,)
        sizes = {k: await self._pool_size(k) for k in kinds}
        usable = [k for k in kinds if sizes[k] > 0]
        possible = sum(sizes.values())
        if not usable:
            return None, 0
        for _ in range(MAX_TRIES):
            kind = random.choices(usable, weights=[sizes[k] for k in usable])[0]
            media, _total = await self.bot.anilist.nsfw_pick_at(kind, random.randrange(sizes[kind]))
            if media is not None and media["id"] not in seen:
                return media, possible
        return None, possible

    @app_commands.command(name="recommend", description="Get a random hentai or ecchi pick")
    @app_commands.describe(content="Hentai, ecchi or both (default: both)")
    @app_commands.choices(content=CONTENT_CHOICES)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def recommend(self, interaction: discord.Interaction, content: Optional[str] = None):
        if not await self._guard(interaction):
            return
        kind = content if content in NSFW_KINDS else "BOTH"
        await interaction.response.defer()
        media, total = await self.next_pick(kind, set())
        if media is None:
            await interaction.followup.send("I couldn't find a pick right now. Try again later.")
            return
        view = ShowView(self, interaction.user.id, media, content=kind, seen={media["id"]})
        view.message = await interaction.followup.send(
            embed=self.pick_embed(media, kind, total), view=view, wait=True
        )

    # ---- top

    @app_commands.command(name="top", description="See the top hentai and ecchi anime")
    @app_commands.describe(content="Hentai, ecchi or both (default: both)")
    @app_commands.choices(content=CONTENT_CHOICES)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def top(self, interaction: discord.Interaction, content: Optional[str] = None):
        if not await self._guard(interaction):
            return
        kind = content if content in NSFW_KINDS else "BOTH"
        await interaction.response.defer()
        shows = await self.bot.anilist.nsfw_top("SCORE", kind)
        if not shows:
            await interaction.followup.send(
                f"I couldn't find any {kind_text(kind).lower()} shows to rank right now."
                "\n-# Data from AniList."
            )
            return
        view = NsfwTopView(self, interaction.user.id, shows, kind=kind)
        view.message = await interaction.followup.send(**view.payload(), wait=True)

    # ---- studio

    async def suggest_studios(self, current: str) -> list[app_commands.Choice[str]]:
        text = current.strip()
        wanted = normalize(text)
        if text and not wanted:  # only symbols: nothing can match
            return [search_choice(text)]
        if not wanted:
            picks = random.sample(STUDIO_SUGGESTIONS, len(STUDIO_SUGGESTIONS))
        else:
            picks = [n for n in STUDIO_SUGGESTIONS if wanted in normalize(n)]
            picks.sort(key=lambda n: not normalize(n).startswith(wanted))
        choices = [app_commands.Choice(name=n, value=n) for n in picks]
        if wanted and not any(normalize(n) == wanted for n in picks):
            choices.append(search_choice(text))  # a studio that is not listed can be searched
        return choices

    @app_commands.command(
        name="studio", description="Look up an animation studio's hentai and ecchi shows"
    )
    @app_commands.describe(name="The studio's name: pick one from the suggestions or type it")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def studio(self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 100]):
        if not await self._guard(interaction):
            return
        query = name.strip()
        if not normalize(query):
            await interaction.response.send_message("Please type a studio's name.", ephemeral=True)
            return
        await interaction.response.defer()
        matches: list[Json] = []
        for term in studio_search_terms(query):  # the spelling as typed first, then the others
            found = await self.bot.anilist.search_studios(term, producers=True)
            matches = rank_matches(term, found)
            if matches:
                break
        studio = None
        if matches:
            try:
                studio = await self.bot.anilist.get_studio(
                    matches[0]["id"], "POPULARITY", adult=True
                )
            except AniListNotFound:
                studio = None
        if studio is None:
            await interaction.followup.send(
                not_found_message(query), allowed_mentions=discord.AllowedMentions.none()
            )
            return
        view = NsfwStudioView(self, interaction.user.id, matches, studio)
        sent = await interaction.followup.send(
            **view.payload(), allowed_mentions=discord.AllowedMentions.none(), wait=True
        )
        if view.has_controls:
            view.message = sent

    @studio.autocomplete("name")
    async def studio_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not can_show_adult(self.bot.settings, interaction):
            return []
        return await self.suggest_studios(current)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(NsfwCog(bot))

"""/anime — look up one anime by title, with its seasons, spin-offs and related shows."""

import asyncio
import logging
import re
from functools import partial
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from kagari.anilist import AniListError, AniListNotFound
from kagari.catalog import normalize
from kagari.embeds import build_media_embed, display_title
from kagari.errors import describe_error
from kagari.franchise import (
    Franchise,
    Related,
    add_franchise_fields,
    build_franchise,
    menu_description,
)
from kagari.showcontrols import ShowControls
from kagari.textutil import truncate

log = logging.getLogger(__name__)

MIN_AUTOCOMPLETE_CHARS = 3  # fewer letters would match far too much
MIN_AUTOCOMPLETE_DIGITS = 2  # but numbers are short titles: "86", "91 Days"
MAX_CHOICES = 25  # Discord shows at most 25 suggestions
ENOUGH_LOCAL_MATCHES = 5  # with this many matches from the title list, AniList is not asked
AUTOCOMPLETE_TIMEOUT = 2.5  # Discord gives bots 3 seconds to answer an autocomplete
MENU_TIMEOUT = 600  # seconds; shorter than the 15 minutes Discord allows for editing the message
_ID_RE = re.compile(r"id:(\d{1,9})")


async def resolve_media(anilist, text: str) -> dict[str, Any]:
    """The anime a typed title or an autocomplete value ("id:123") stands for.

    Raises AniListNotFound when there is none (or it is adult-only).
    """
    match = _ID_RE.fullmatch(text)
    if match:
        return await anilist.get_by_id(int(match.group(1)))
    return await anilist.get_by_search(text)


def too_short(text: str) -> bool:
    """True while a typed text is too short to suggest anything.

    Only numbers ("86") may start with 2 characters. Letters, or letters mixed with numbers,
    still wait for 3. Every title box that suggests shows asks this one question.
    """
    minimum = MIN_AUTOCOMPLETE_DIGITS if normalize(text).isdigit() else MIN_AUTOCOMPLETE_CHARS
    return len(text) < minimum


def media_choice(media: dict[str, Any]) -> Optional[app_commands.Choice[str]]:
    """One suggestion for a show: its title and year, worth "id:123" (None without a usable id)."""
    media_id = media.get("id")
    if not isinstance(media_id, int) or isinstance(media_id, bool):
        return None
    label = display_title(media.get("title"))
    if media.get("seasonYear"):
        label += f" ({media['seasonYear']})"
    return app_commands.Choice(name=truncate(label, 100), value=f"id:{media_id}")


def search_choice(text: str) -> app_commands.Choice[str]:
    """'Search for ...' as a fallback, so the list is never empty and the command still works."""
    shown = truncate(text, 80)
    return app_commands.Choice(name=f"🔎 Search for “{shown}”", value=text[:100])


class RelatedSelect(discord.ui.Select):
    def __init__(self, related: list[Related]):
        options = [
            discord.SelectOption(
                label=truncate(item.title, 100) or "Unknown title",
                value=str(item.id),
                description=menu_description(item) or None,
            )
            for item in related
        ]
        super().__init__(
            placeholder=f"Related shows ({len(options)}): pick one to open it",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view.open_related(interaction, int(self.values[0]))


class RelatedView(ShowControls, discord.ui.View):
    """The controls under an /anime result: a dropdown of related shows (when there are any),
    a dropdown to add the show to your watchlist and a button to ask for episode messages.

    The person who ran the command gets the message updated in place when they pick a related
    show. Anyone else who picks something gets their own private copy, so one person cannot change
    what others are reading. The watchlist and Notify controls work for whoever presses them: they
    change that person's own list and the answer is private to them.
    """

    def __init__(
        self,
        cog: "LookupCog",
        owner_id: int,
        related: list[Related],
        media: Optional[dict[str, Any]] = None,
    ):
        super().__init__(timeout=MENU_TIMEOUT)
        self.cog = cog
        self.owner_id = owner_id
        self.media: dict[str, Any] = media or {}  # the show on the card
        self.message: Optional[discord.Message] = None
        self.busy = False
        if related:
            self.add_item(RelatedSelect(related))
        self.add_controls()

    async def open_related(self, interaction: discord.Interaction, media_id: int) -> None:
        if self.busy:  # a second pick while the first is still loading
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()
            try:
                media = await self.cog.bot.anilist.get_by_id(media_id)
            except AniListError as exc:
                await interaction.followup.send(
                    describe_error(exc) or "I couldn't load that one.", ephemeral=True
                )
                return
            embed, view = await self.cog.render(media, interaction.user.id)
            if interaction.user.id == self.owner_id:
                self.stop()
                if view is not None:
                    view.message = interaction.message
                await interaction.edit_original_response(embed=embed, view=view)
            else:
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


class LookupCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # Suggestion requests still running, by lower-cased text. See _fetch_suggestions.
        self._suggestions: dict[str, asyncio.Future] = {}

    async def render(
        self, media: dict[str, Any], viewer_id: int
    ) -> tuple[discord.Embed, RelatedView]:
        """The embed (with series info) and its controls: the dropdown of related shows (when
        there are any), the watchlist dropdown and, for a show that still airs, Notify me."""
        franchise: Franchise = await build_franchise(self.bot.anilist, media)
        embed = build_media_embed(media)
        add_franchise_fields(embed, franchise)
        return embed, RelatedView(self, viewer_id, franchise.menu, media)

    @app_commands.command(
        name="anime", description="Look up an anime: synopsis, score, seasons, spin-offs and more"
    )
    @app_commands.describe(title="Start typing a title, then pick a match from the list")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def anime(self, interaction: discord.Interaction, title: app_commands.Range[str, 1, 100]):
        query = title.strip()
        if not query:
            await interaction.response.send_message("Please type an anime title.", ephemeral=True)
            return
        await interaction.response.defer()
        try:
            media = await resolve_media(self.bot.anilist, query)
        except AniListNotFound:
            safe = discord.utils.escape_mentions(discord.utils.escape_markdown(truncate(title, 80)))
            await interaction.followup.send(
                f"I couldn't find an anime matching **{safe}**. Try another spelling, "
                "or pick one of the suggestions as you type.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        embed, view = await self.render(media, interaction.user.id)
        kwargs: dict[str, Any] = {"embed": embed, "wait": True}
        if view is not None:
            kwargs["view"] = view
        sent = await interaction.followup.send(**kwargs)
        if view is not None:
            view.message = sent

    async def _fetch_suggestions(self, text: str) -> list[dict[str, Any]]:
        """Ask AniList for suggestions, giving up on waiting after AUTOCOMPLETE_TIMEOUT seconds.

        Giving up only stops *waiting*. The request itself keeps running, so its answer still
        lands in the client's cache and the next keystroke (or the same text again) is served
        instantly. Cancelling it, as a plain wait_for would, threw the answer away every time
        the first request after a quiet moment was a little slow.
        """
        key = text.casefold()
        task = self._suggestions.get(key)
        if task is None:
            task = asyncio.ensure_future(self.bot.anilist.autocomplete(text))
            self._suggestions[key] = task
            task.add_done_callback(partial(self._suggestion_finished, key))
        return await asyncio.wait_for(asyncio.shield(task), AUTOCOMPLETE_TIMEOUT)

    def _suggestion_finished(self, key: str, task: asyncio.Future) -> None:
        if self._suggestions.get(key) is task:
            del self._suggestions[key]
        if not task.cancelled():
            task.exception()  # marks it as seen, so a failure nobody waited for is not noise

    @anime.autocomplete("title")
    async def anime_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self.suggest(current)

    async def suggest(self, current: str) -> list[app_commands.Choice[str]]:
        """Title suggestions for a box being typed in (also used by /watchlist add)."""
        text = current.strip()
        if not text:  # nothing typed yet: a few popular titles to pick from, different every time
            return [c for c in map(media_choice, self.popular_media()) if c is not None]
        if too_short(text):
            return []
        results = await self.find_media(text)
        choices = [choice for choice in map(media_choice, results) if choice is not None]
        if not choices:
            log.info("Autocomplete for %r found no matches", text)
            return [search_choice(text)]
        return choices

    def popular_media(self) -> list[dict[str, Any]]:
        """A few popular shows, different every time: what an empty title box suggests.

        Used by every title box that suggests shows (also /vote's).
        """
        return [entry.as_media() for entry in self.bot.catalog.popular(MAX_CHOICES)]

    async def find_media(self, text: str) -> list[dict[str, Any]]:
        """Up to MAX_CHOICES anime matching a (non-empty, stripped) text, best first.

        Used by every title box that suggests shows (also /vote's list of titles).
        """
        # Our own title list first: it understands half-typed words ("friere" -> Frieren), costs no
        # AniList request and answers instantly. AniList's search only matches whole words, so it
        # is the backup for titles the list does not have (and the only source until it is built).
        results = [entry.as_media() for entry in self.bot.catalog.search(text, limit=MAX_CHOICES)]
        # Text with no letters or digits at all (only emoji or symbols) can match nothing, so
        # AniList is not asked: the plain search choice comes back at once.
        if len(results) < ENOUGH_LOCAL_MATCHES and normalize(text):
            try:
                live = await self._fetch_suggestions(text)
            except asyncio.TimeoutError:
                log.warning("Autocomplete for %r timed out after %.1fs", text, AUTOCOMPLETE_TIMEOUT)
                live = []
            except AniListError as exc:
                log.warning("Autocomplete for %r failed: %s: %s", text, type(exc).__name__, exc)
                live = []
            known = {m["id"] for m in results}
            results += [m for m in live if m.get("id") not in known]
        return results[:MAX_CHOICES]


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(LookupCog(bot))

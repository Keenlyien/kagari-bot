"""/watchlist — your own list of anime: plan to watch, watching, completed, with ratings.

Every reply is private (only you see it), because the list is personal.
"""

import logging
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from kagari.adult import can_show_adult
from kagari.anilist import AniListError, AniListNotFound
from kagari.catalog import normalize
from kagari.cogs.lookup import resolve_media, search_choice
from kagari.cogs.season import detail_lines
from kagari.db import (
    COMPLETED,
    MAX_ITEMS,
    MAX_RATING,
    MIN_RATING,
    PLANNING,
    STATUSES,
    WATCHING,
    WatchItem,
)
from kagari.embeds import display_title, parse_color
from kagari.showlabels import STATUS_EMOJI, STATUS_NAMES, named, safe
from kagari.textutil import truncate

log = logging.getLogger(__name__)

STATUS_CHOICES = [
    app_commands.Choice(name=STATUS_NAMES[PLANNING], value=PLANNING),
    app_commands.Choice(name=STATUS_NAMES[WATCHING], value=WATCHING),
    app_commands.Choice(name=STATUS_NAMES[COMPLETED], value=COMPLETED),
]
CARDS_PER_PAGE = 5  # one embed per card; Discord allows 10 embeds per message
MAX_CHOICES = 25  # Discord shows at most 25 suggestions
VIEW_TIMEOUT = 600  # seconds; shorter than the 15 minutes Discord allows for editing the message
ID_PREFIX = "id:"  # autocomplete values name a show by its AniList id, as /anime does


# ---------------------------------------------------------------- text helpers


def choice_label(item: WatchItem) -> str:
    """The show as it appears in the suggestion list: plain text, status and rating at the end."""
    year = f" ({item.year})" if item.year else ""
    tail = f" · {STATUS_NAMES[item.status]}"
    if item.rating:
        tail += f" · ⭐ {item.rating}/10"
    return truncate(item.title, 100 - len(year) - len(tail)) + year + tail


# ---------------------------------------------------------------- finding a show on your list


def match_item(items: list[WatchItem], text: str) -> tuple[Optional[WatchItem], Optional[str]]:
    """The show on the list that `text` means. Returns (item, None), or (None, why not).

    `text` is an autocomplete value ("id:123") or something typed. Typed text matches a title
    exactly, then by its start, then by containing all its words; the first of these that finds
    anything must find exactly one show. The reasons are "none" and "ambiguous".
    """
    text = text.strip()
    if text.startswith(ID_PREFIX):
        digits = text[len(ID_PREFIX) :]
        wanted = int(digits) if digits.isdigit() else None
        found = [i for i in items if i.anime_id == wanted]
        return (found[0], None) if found else (None, "none")

    query = normalize(text)
    if not query:
        return None, "none"
    words = query.split()
    tiers = (
        lambda title: title == query,
        lambda title: title.startswith(query),
        lambda title: all(w in title for w in words),
    )
    normalized = [(item, normalize(item.title)) for item in items]
    for test in tiers:
        hits = [item for item, title in normalized if test(title)]
        if len(hits) == 1:
            return hits[0], None
        if len(hits) > 1:
            return None, "ambiguous"
    return None, "none"


def list_choices(items: list[WatchItem], current: str) -> list[app_commands.Choice[str]]:
    """Suggestions drawn from your own list, narrowed by what has been typed so far."""
    query = normalize(current)
    if query:
        words = query.split()
        hits = [(normalize(i.title), i) for i in items]
        hits = [(t, i) for t, i in hits if all(w in t for w in words)]
        hits.sort(key=lambda pair: not pair[0].startswith(query))  # stable: starts-with first
        chosen = [item for _, item in hits]
    else:
        chosen = list(items)
    return [
        app_commands.Choice(name=choice_label(item), value=f"{ID_PREFIX}{item.anime_id}")
        for item in chosen[:MAX_CHOICES]
    ]


# ---------------------------------------------------------------- the list


def hidden_note(hidden: int) -> str:
    """Said when adult entries are left out of a list because of where it was asked for."""
    return (
        f"{hidden} adult {'entry is' if hidden == 1 else 'entries are'} hidden here. "
        "They show in age-restricted channels."
    )


def page_count(total: int) -> int:
    return max(1, -(-total // CARDS_PER_PAGE))


def build_card(item: WatchItem, media: Optional[dict[str, Any]] = None) -> discord.Embed:
    """One show of your list as a card: cover, your status and rating, then AniList's details.

    `media` is what AniList knows about the show. Without it (AniList did not answer, or no longer
    lists the show) the card is built from what was saved when you added it: title, year, status.
    """
    media = media or {}
    cover = media.get("coverImage") or {}
    embed = discord.Embed(
        title=truncate(item.title, 256),
        url=media.get("siteUrl") or None,
        color=parse_color(cover.get("color")),
    )
    if cover.get("large"):
        embed.set_thumbnail(url=cover["large"])

    status = f"{STATUS_EMOJI[item.status]} **{STATUS_NAMES[item.status]}**"
    if item.status == COMPLETED:
        status += f" · ⭐ Your rating: {item.rating}/10" if item.rating else " · not rated yet"
    lines = [status, *detail_lines(media, score_note=" on AniList")]
    if not media and item.year:
        lines.append(f"🗓️ {item.year}")
    embed.description = "\n".join(lines)
    return embed


class WatchlistView(discord.ui.View):
    """Your list as cards, five to a page, with Previous / Next and Status buttons.

    `items` is your whole list; the Status button narrows it (All, then each status you have shows
    in). Covers and scores come from AniList one page at a time; if AniList does not answer, the
    cards fall back to what was saved when you added the show. Only the person who ran the command
    can use the buttons.
    """

    def __init__(
        self,
        owner_id: int,
        anilist,
        items: list[WatchItem],
        status: Optional[str] = None,
        allow_adult: bool = False,
    ):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.owner_id = owner_id
        self.allow_adult = allow_adult  # adult entries are in `items`: ask AniList for them too
        self.anilist = anilist
        self.items = items
        self.counts = {s: sum(1 for i in items if i.status == s) for s in STATUSES}
        self.filters: list[Optional[str]] = [None, *[s for s in STATUSES if self.counts[s]]]
        self.status = status if status in self.filters else None
        self.page = 0
        self.busy = False
        self.degraded = False  # True when the last page could not get its details from AniList
        self.message: Optional[discord.Message] = None
        self._sync_buttons()

    # ---- what is shown

    @property
    def shown(self) -> list[WatchItem]:
        """Everything the current filter lets through."""
        return [i for i in self.items if self.status is None or i.status == self.status]

    @property
    def pages(self) -> int:
        return page_count(len(self.shown))

    def content(self) -> str:
        total = len(self.shown)
        scope = "all" if self.status is None else STATUS_NAMES[self.status]
        summary = " · ".join(
            f"{STATUS_NAMES[s]} {self.counts[s]}" for s in STATUSES if self.counts[s]
        )
        text = (
            f"📋 **Your watchlist** · {scope} · {total} show{'s' * (total != 1)}"
            f" · page {self.page + 1}/{self.pages}\n-# {summary}. Data from AniList."
        )
        if self.degraded:
            text += "\n-# AniList did not answer, so covers and scores are missing for now."
        return text

    async def payload(self) -> dict[str, Any]:
        """The message for the current page. Looks the page's shows up on AniList (one request)."""
        start = self.page * CARDS_PER_PAGE
        chunk = self.shown[start : start + CARDS_PER_PAGE]
        media: dict[int, Any] = {}
        self.degraded = False
        try:
            media = await self.anilist.get_media_by_ids(
                [i.anime_id for i in chunk], allow_adult=self.allow_adult
            )
        except AniListError as exc:
            log.warning("Could not load details for the watchlist page: %s", exc)
            self.degraded = True
        return {
            "content": self.content(),
            "embeds": [build_card(i, media.get(i.anime_id)) for i in chunk],
            "view": self,
        }

    def _sync_buttons(self) -> None:
        """Show only the buttons that do something."""
        self.clear_items()
        if self.pages > 1:
            self.previous_page.disabled = self.page <= 0
            self.next_page.disabled = self.page >= self.pages - 1
            self.indicator.label = f"{self.page + 1} / {self.pages}"
            for button in (self.previous_page, self.indicator, self.next_page):
                self.add_item(button)
        if len(self.filters) > 2:  # with a single status, "All" and that status are the same list
            name = "All" if self.status is None else STATUS_NAMES[self.status]
            self.status_button.label = f"Status: {name}"
            self.add_item(self.status_button)

    # ---- interaction

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "These buttons belong to whoever ran /watchlist list.", ephemeral=True
            )
            return False
        return True

    async def _change(
        self, interaction: discord.Interaction, *, step: int = 0, cycle: bool = False
    ):
        """Move to another page (`step`) or to the next status (`cycle`), then redraw."""
        if self.busy:  # the last press is still loading its page
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()  # loading cards can take longer than 3 seconds
            if cycle:
                self.status = self.filters[
                    (self.filters.index(self.status) + 1) % len(self.filters)
                ]
                self.page = 0  # a different list: start at the top
            else:
                self.page = min(max(self.page + step, 0), self.pages - 1)
            self._sync_buttons()
            await interaction.edit_original_response(**await self.payload())
        finally:
            self.busy = False

    @discord.ui.button(label="Previous", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._change(interaction, step=-1)

    @discord.ui.button(label="1 / 1", style=discord.ButtonStyle.secondary, disabled=True)
    async def indicator(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()  # disabled, so never pressed; here for completeness

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.primary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._change(interaction, step=1)

    @discord.ui.button(emoji="🗂️", label="Status: All", style=discord.ButtonStyle.success)
    async def status_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._change(interaction, cycle=True)

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


# ---------------------------------------------------------------- the commands


class WatchlistCog(commands.GroupCog, name="watchlist", description="Keep track of what you watch"):
    def __init__(self, bot):
        super().__init__()  # required by discord.py for a cog that is a command group
        self.bot = bot

    @property
    def db(self):
        return self.bot.watchlist

    async def _say(self, interaction: discord.Interaction, text: str) -> None:
        await interaction.followup.send(
            text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _visible(self, interaction: discord.Interaction) -> tuple[list[WatchItem], bool, int]:
        """The person's list as it may be shown here: (items, adult entries included, how many
        adult entries are hidden). Adult entries (added from /nsfw) show only in age-restricted
        channels, and only while the bot's owner has /nsfw turned on."""
        items = await self.db.items(interaction.user.id)
        if can_show_adult(self.bot.settings, interaction):
            return items, True, 0
        visible = [i for i in items if not i.adult]
        return visible, False, len(items) - len(visible)

    async def _find(self, interaction: discord.Interaction, text: str) -> Optional[WatchItem]:
        """The show on the person's list that `text` means, or None after telling them why not."""
        item, problem = match_item((await self._visible(interaction))[0], text)
        if item is not None:
            return item
        shown = text if not text.startswith(ID_PREFIX) else "that show"
        if problem == "ambiguous":
            await self._say(
                interaction,
                f"More than one show on your watchlist matches **{safe(shown)}**. "
                "Pick one from the suggestions as you type.",
            )
        else:
            await self._say(
                interaction,
                f"I couldn't find **{safe(shown)}** on your watchlist. Pick one of the "
                "suggestions as you type, or see everything with `/watchlist list`.",
            )
        return None

    async def _list_suggestions(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            return list_choices((await self._visible(interaction))[0], current)
        except Exception:  # a suggestion box must never raise; the command itself will explain
            log.warning("Could not load watchlist suggestions", exc_info=True)
            return []

    # ---- add

    @app_commands.command(name="add", description="Add an anime to your watchlist")
    @app_commands.describe(
        title="Start typing a title, then pick a match from the list",
        status="Where to put it (default: plan to watch)",
    )
    @app_commands.choices(status=STATUS_CHOICES)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def add(
        self,
        interaction: discord.Interaction,
        title: app_commands.Range[str, 1, 100],
        status: Optional[str] = None,
    ):
        query = title.strip()
        if not query:
            await interaction.response.send_message("Please type an anime title.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            media = await resolve_media(self.bot.anilist, query)
        except AniListNotFound:
            await self._say(
                interaction,
                f"I couldn't find an anime matching **{safe(title)}**. Try another spelling, "
                "or pick one of the suggestions as you type.",
            )
            return
        chosen = status if status in STATUS_NAMES else PLANNING
        year = media.get("seasonYear") or (media.get("startDate") or {}).get("year")
        outcome, item = await self.db.add(
            interaction.user.id, media["id"], display_title(media.get("title")), year, chosen
        )
        if outcome == "full":
            await self._say(
                interaction,
                f"Your watchlist is full ({MAX_ITEMS} shows). "
                "Remove one with `/watchlist remove` first.",
            )
        elif outcome == "exists":
            await self._say(
                interaction,
                f"{named(item)} is already on your watchlist as **{STATUS_NAMES[item.status]}**. "
                "Use `/watchlist set` to change it.",
            )
        else:
            text = f"✅ Added {named(item)} to your watchlist as **{STATUS_NAMES[chosen]}**."
            if chosen == COMPLETED:
                text += " Rate it with `/watchlist rate`."
            await self._say(interaction, text)

    @add.autocomplete("title")
    async def add_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        lookup = self.bot.get_cog("LookupCog")
        if lookup is None:  # the title suggester lives in /anime's cog
            text = current.strip()
            return [search_choice(text)] if text else []
        return await lookup.suggest(current)

    # ---- list

    @app_commands.command(name="list", description="Show your watchlist as cards")
    @app_commands.describe(status="Start with only this status (default: everything)")
    @app_commands.choices(status=STATUS_CHOICES)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def show_list(self, interaction: discord.Interaction, status: Optional[str] = None):
        await interaction.response.defer(ephemeral=True)
        which = status if status in STATUS_NAMES else None
        items, adult_shown, hidden = await self._visible(interaction)
        if not items:
            text = "Your watchlist is empty. Add a show with `/watchlist add`."
            if hidden:
                text += f"\n-# {hidden_note(hidden)}"
            await self._say(interaction, text)
            return
        if which is not None and not any(i.status == which for i in items):
            await self._say(interaction, f"You have nothing marked **{STATUS_NAMES[which]}** yet.")
            return
        view = WatchlistView(
            interaction.user.id, self.bot.anilist, items, which, allow_adult=adult_shown
        )
        payload = await view.payload()
        if hidden:
            payload["content"] += f"\n-# {hidden_note(hidden)}"
        if not view.children:  # one page and one status: nothing to press
            payload.pop("view")
        sent = await interaction.followup.send(
            **payload,
            ephemeral=True,
            wait=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = sent

    # ---- set

    @app_commands.command(name="set", description="Change a show's status on your watchlist")
    @app_commands.describe(
        title="Pick a show from your watchlist", status="The status to move it to"
    )
    @app_commands.choices(status=STATUS_CHOICES)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def set_status(
        self,
        interaction: discord.Interaction,
        title: app_commands.Range[str, 1, 100],
        status: str,
    ):
        await interaction.response.defer(ephemeral=True)
        item = await self._find(interaction, title)
        if item is None:
            return
        if status not in STATUS_NAMES:
            await self._say(interaction, "Please pick a status from the list.")
            return
        if item.status == status:
            await self._say(interaction, f"{named(item)} is already **{STATUS_NAMES[status]}**.")
            return
        moved = await self.db.set_status(interaction.user.id, item.anime_id, status)
        if moved is None:  # removed a moment ago, for example from another device
            await self._say(interaction, f"{named(item)} is no longer on your watchlist.")
            return
        before, after = moved
        text = (
            f"{STATUS_EMOJI[status]} Moved {named(after)} from **{STATUS_NAMES[before.status]}** "
            f"to **{STATUS_NAMES[status]}**."
        )
        if before.rating and status != COMPLETED:
            text += f" Its rating of {before.rating}/10 was cleared."
        if status == COMPLETED:
            text += " Rate it with `/watchlist rate`."
        await self._say(interaction, text)

    # ---- rate

    @app_commands.command(name="rate", description="Rate a completed show from 1 to 10")
    @app_commands.describe(
        title="Pick a show from your watchlist",
        rating=f"{MIN_RATING} (worst) to {MAX_RATING} (best)",
    )
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def rate(
        self,
        interaction: discord.Interaction,
        title: app_commands.Range[str, 1, 100],
        rating: app_commands.Range[int, MIN_RATING, MAX_RATING],
    ):
        await interaction.response.defer(ephemeral=True)
        item = await self._find(interaction, title)
        if item is None:
            return
        outcome, rated, previous = await self.db.rate(interaction.user.id, item.anime_id, rating)
        if outcome == "missing":
            await self._say(interaction, f"{named(item)} is no longer on your watchlist.")
        elif outcome == "not_completed":
            await self._say(
                interaction,
                f"{named(item)} is **{STATUS_NAMES[item.status]}**. You can rate a show once it is "
                "**Completed**. Use `/watchlist set` first.",
            )
        else:
            text = f"⭐ Rated {named(rated)} {rating}/10."
            if previous and previous != rating:
                text += f" (It was {previous}/10.)"
            await self._say(interaction, text)

    # ---- remove

    @app_commands.command(name="remove", description="Remove a show from your watchlist")
    @app_commands.describe(title="Pick a show from your watchlist")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def remove(
        self, interaction: discord.Interaction, title: app_commands.Range[str, 1, 100]
    ):
        await interaction.response.defer(ephemeral=True)
        item = await self._find(interaction, title)
        if item is None:
            return
        removed = await self.db.remove(interaction.user.id, item.anime_id)
        if removed is None:
            await self._say(interaction, f"{named(item)} is no longer on your watchlist.")
        else:
            await self._say(interaction, f"🗑️ Removed {named(removed)} from your watchlist.")

    @set_status.autocomplete("title")
    async def set_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._list_suggestions(interaction, current)

    @rate.autocomplete("title")
    async def rate_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._list_suggestions(interaction, current)

    @remove.autocomplete("title")
    async def remove_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._list_suggestions(interaction, current)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(WatchlistCog(bot))

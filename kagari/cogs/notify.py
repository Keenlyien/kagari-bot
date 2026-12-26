"""/notify — a private message when a new episode of a show you picked airs.

`/notify add <anime>` picks a show, `/notify list` shows your picks, `/notify remove <anime>` drops
one. Every reply is private. A background task asks AniList, about every 10 minutes, which of the
picked shows aired an episode since the last look, and sends each person who picked one a direct
message. If a person's direct messages are closed the message is skipped (and logged).

The times are AniList's, which are the Japanese broadcast times: a streaming service may have the
episode later.
"""

import asyncio
import logging
import time
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from kagari.adult import can_show_adult
from kagari.anilist import AniListError, AniListNotFound
from kagari.catalog import normalize
from kagari.cogs.lookup import resolve_media, search_choice
from kagari.cogs.season import detail_lines
from kagari.cogs.watchlist import (
    CARDS_PER_PAGE,
    ID_PREFIX,
    VIEW_TIMEOUT,
    hidden_note,
    match_item,
    page_count,
)
from kagari.db import MAX_NOTIFY, NotifyItem
from kagari.embeds import display_title, parse_color
from kagari.showlabels import safe
from kagari.textutil import truncate

log = logging.getLogger(__name__)

CHECK_EVERY = 600  # seconds between looks at AniList
START_DELAY = 30  # seconds after start-up before the first look, so start-up work goes first
MAX_CATCH_UP = 24 * 3600  # after a long stop, only episodes of the last 24 hours are announced
ENDED = ("FINISHED", "CANCELLED")  # shows that will never air another episode
MAX_CHOICES = 25  # Discord shows at most 25 suggestions
EPISODES_SHOWN = 5  # more episodes than this in one message are written as a range


# ---------------------------------------------------------------- the message


def episode_text(episodes: list[int]) -> str:
    """ "Episode 5", "Episodes 5 and 6", "Episodes 5, 6 and 7" or, for many, "Episodes 5 to 12"."""
    eps = sorted(set(episodes))
    if len(eps) == 1:
        return f"Episode {eps[0]}"
    if len(eps) > EPISODES_SHOWN:
        return f"Episodes {eps[0]} to {eps[-1]}"
    return "Episodes " + ", ".join(str(e) for e in eps[:-1]) + f" and {eps[-1]}"


def build_notice(
    media: dict[str, Any], episodes: list[int], airing_at: int, *, final: bool, adult: bool = False
) -> discord.Embed:
    """The direct message for one show: which episode(s), when, and a link.

    For an adult pick (from /nsfw) there is no cover: a direct message is not an age-restricted
    channel.
    """
    verb = "aired" if len(set(episodes)) == 1 else "have aired"
    lines = [
        f"{episode_text(episodes)} {verb} <t:{airing_at}:R>.",
        "This is the Japanese broadcast time, so a streaming service may have it later.",
    ]
    if final:
        lines.append("That was the final episode, so I've removed it from your notifications.")
    cover = media.get("coverImage") or {}
    embed = discord.Embed(
        title=truncate("🔔 " + display_title(media.get("title")), 256),
        url=media.get("siteUrl") or None,
        description="\n".join(lines),
        color=parse_color(cover.get("color")),
    )
    if cover.get("large") and not adult:
        embed.set_thumbnail(url=cover["large"])
    if not final:
        embed.set_footer(text="Stop these messages with /notify remove")
    return embed


def subscription_choices(items: list[NotifyItem], current: str) -> list[app_commands.Choice[str]]:
    """Suggestions drawn from your own picks, narrowed by what has been typed so far."""
    query = normalize(current)
    words = query.split()
    hits = [(normalize(i.title), i) for i in items]
    hits = [(t, i) for t, i in hits if all(w in t for w in words)]
    hits.sort(key=lambda pair: not pair[0].startswith(query))  # stable: starts-with first
    return [
        app_commands.Choice(name=truncate(i.title, 100), value=f"{ID_PREFIX}{i.anime_id}")
        for _, i in hits[:MAX_CHOICES]
    ]


# ---------------------------------------------------------------- the list, as cards


def build_card(item: NotifyItem, media: Optional[dict[str, Any]] = None) -> discord.Embed:
    """One show you get messages about as a card: cover, when its next episode airs, details.

    `media` is what AniList knows about the show. Without it (AniList did not answer, or no longer
    lists the show) the card is built from the title saved when you picked it.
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
    lines = ["🔔 **You get a message when a new episode airs**"]
    upcoming = media.get("nextAiringEpisode") or {}
    episode, airing_at = upcoming.get("episode"), upcoming.get("airingAt")
    if isinstance(episode, int) and isinstance(airing_at, int):
        lines.append(f"⏭️ Next: episode {episode} <t:{airing_at}:R>")
    lines += detail_lines(media, score_note=" on AniList")
    embed.description = "\n".join(lines)
    return embed


class NotifyListView(discord.ui.View):
    """The shows you get messages about as cards, five to a page, with Previous / Next buttons.

    `items` is the whole list. Covers and details come from AniList one page at a time; if AniList
    does not answer, the cards fall back to the saved titles. Only the person who ran the command
    can use the buttons.
    """

    def __init__(
        self,
        owner_id: int,
        anilist,
        items: list[NotifyItem],
        *,
        allow_adult: bool = False,
        hidden: int = 0,
    ):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.owner_id = owner_id
        self.anilist = anilist
        self.items = items
        self.allow_adult = allow_adult  # adult picks are in `items`: ask AniList for them too
        self.hidden = hidden  # adult picks left out of `items` because of where this was asked
        self.page = 0
        self.busy = False
        self.degraded = False  # True when the last page could not get its details from AniList
        self.message: Optional[discord.Message] = None
        self._sync_buttons()

    @property
    def pages(self) -> int:
        return page_count(len(self.items))

    def content(self) -> str:
        text = f"🔔 **Your episode messages** ({len(self.items)} of {MAX_NOTIFY})"
        if self.pages > 1:
            text += f" · page {self.page + 1}/{self.pages}"
        text += (
            "\n-# Data from AniList. The times are the Japanese broadcast times: a streaming "
            "service may have the episode later. Remove one with `/notify remove`."
        )
        if self.degraded:
            text += "\n-# AniList did not answer, so covers and details are missing for now."
        if self.hidden:
            text += f"\n-# {hidden_note(self.hidden)}"
        return text

    async def payload(self) -> dict[str, Any]:
        """The message for the current page. Looks the page's shows up on AniList (one request)."""
        start = self.page * CARDS_PER_PAGE
        chunk = self.items[start : start + CARDS_PER_PAGE]
        media: dict[int, Any] = {}
        self.degraded = False
        try:
            media = await self.anilist.get_media_by_ids(
                [i.anime_id for i in chunk], allow_adult=self.allow_adult
            )
        except AniListError as exc:
            log.warning("Could not load details for the notification page: %s", exc)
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

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "These buttons belong to whoever ran /notify list.", ephemeral=True
            )
            return False
        return True

    async def _change(self, interaction: discord.Interaction, step: int) -> None:
        if self.busy:  # the last press is still loading its page
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()  # loading cards can take longer than 3 seconds
            self.page = min(max(self.page + step, 0), self.pages - 1)
            self._sync_buttons()
            await interaction.edit_original_response(**await self.payload())
        finally:
            self.busy = False

    @discord.ui.button(label="Previous", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._change(interaction, -1)

    @discord.ui.button(label="1 / 1", style=discord.ButtonStyle.secondary, disabled=True)
    async def indicator(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()  # disabled, so never pressed; here for completeness

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.primary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._change(interaction, 1)

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


# ---------------------------------------------------------------- the command group


class NotifyCog(
    commands.GroupCog, name="notify", description="Get a message when a new episode airs"
):
    def __init__(self, bot, *, start_delay: float = START_DELAY, every: float = CHECK_EVERY):
        super().__init__()  # required by discord.py for a cog that is a command group
        self.bot = bot
        self.start_delay = start_delay
        self.every = every

    @property
    def db(self):
        return self.bot.notify

    async def _visible(self, interaction: discord.Interaction) -> tuple[list[NotifyItem], int]:
        """The person's picks as they may be shown here, and how many adult ones are hidden.
        Adult picks (from /nsfw) show only in age-restricted channels with /nsfw turned on."""
        items = await self.db.items(interaction.user.id)
        if can_show_adult(self.bot.settings, interaction):
            return items, 0
        visible = [i for i in items if not i.adult]
        return visible, len(items) - len(visible)

    async def _say(self, interaction: discord.Interaction, text: str) -> None:
        await interaction.followup.send(
            text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    # ---- add

    @app_commands.command(name="add", description="Message me when a new episode of this airs")
    @app_commands.describe(title="Start typing a title, then pick a match from the list")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def add(self, interaction: discord.Interaction, title: app_commands.Range[str, 1, 100]):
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
        shown = display_title(media.get("title"))
        if media.get("status") in ENDED:
            await self._say(
                interaction,
                f"**{safe(shown)}** has already finished airing, so there is nothing to "
                "message you about.",
            )
            return
        outcome = await self.db.add(interaction.user.id, media["id"], shown)
        if outcome == "full":
            await self._say(
                interaction,
                f"You already get messages about {MAX_NOTIFY} shows, which is the most I can "
                "keep for one person. Remove one with `/notify remove` first.",
            )
        elif outcome == "exists":
            await self._say(interaction, f"You already get messages about **{safe(shown)}**.")
        else:
            await self._say(
                interaction,
                f"🔔 I'll message you when a new episode of **{safe(shown)}** airs. "
                "Allow direct messages from server members, or I can't reach you. "
                "The times are the Japanese broadcast times, so a streaming service may "
                "have the episode later.",
            )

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

    @app_commands.command(name="list", description="Show the shows you get messages about")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def show_list(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        items, hidden = await self._visible(interaction)
        if not items:
            text = "You don't get messages about any show yet. Add one with `/notify add`."
            if hidden:
                text += f"\n-# {hidden_note(hidden)}"
            await self._say(interaction, text)
            return
        view = NotifyListView(
            interaction.user.id,
            self.bot.anilist,
            items,
            allow_adult=can_show_adult(self.bot.settings, interaction),
            hidden=hidden,
        )
        payload = await view.payload()
        if not view.children:  # one page: nothing to press
            payload.pop("view")
        view.message = await interaction.followup.send(
            **payload,
            ephemeral=True,
            wait=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ---- remove

    @app_commands.command(name="remove", description="Stop getting messages about a show")
    @app_commands.describe(title="Pick one of your shows from the list")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def remove(
        self, interaction: discord.Interaction, title: app_commands.Range[str, 1, 100]
    ):
        await interaction.response.defer(ephemeral=True)
        item, problem = match_item((await self._visible(interaction))[0], title)
        if item is None:
            shown = "that show" if title.strip().startswith(ID_PREFIX) else title
            if problem == "ambiguous":
                text = (
                    f"More than one of your shows matches **{safe(shown)}**. "
                    "Pick one from the suggestions as you type."
                )
            else:
                text = (
                    f"**{safe(shown)}** isn't on your list. Pick one of the suggestions as you "
                    "type, or see everything with `/notify list`."
                )
            await self._say(interaction, text)
            return
        await self.db.remove(interaction.user.id, item.anime_id)
        await self._say(
            interaction, f"🔕 I won't message you about **{safe(item.title)}** any more."
        )

    @remove.autocomplete("title")
    async def remove_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            return subscription_choices((await self._visible(interaction))[0], current)
        except Exception:  # a suggestion box must never raise; the command itself will explain
            log.warning("Could not load notification suggestions", exc_info=True)
            return []

    # ---------------------------------------------------------------- the background check

    async def _send(self, user_id: int, embed: discord.Embed) -> str:
        """Send one direct message. Returns "sent", "closed", "failed" or "gone" (no such user)."""
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            await user.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            return "sent"
        except discord.NotFound:
            log.info("Notifications: user %s no longer exists", user_id)
            return "gone"
        except discord.Forbidden:
            log.info("Notifications: user %s has direct messages closed; skipped", user_id)
            return "closed"
        except discord.HTTPException:
            log.warning("Notifications: could not message user %s", user_id, exc_info=True)
            return "failed"

    async def check_once(self, now: Optional[int] = None) -> int:
        """Message everyone whose picked shows aired an episode since the last look.

        Returns how many messages were sent. If AniList cannot answer this raises, and the time of
        the last look stays where it was, so the next try covers the same stretch (up to 24 hours).
        """
        now = int(time.time()) if now is None else int(now)
        last = await self.db.last_check()
        subscriptions = await self.db.everyone()
        if last is None or not subscriptions:
            await self.db.set_last_check(now)  # nothing to announce; start counting from now
            return 0
        start = max(last, now - MAX_CATCH_UP)
        if start >= now:
            return 0  # the clock went backwards: wait until it has caught up
        ids = sorted({anime_id for _, anime_id, _, _, _ in subscriptions})
        entries, cut_off = await self.bot.anilist.airing_for(ids, start, now)
        if cut_off:
            log.warning("Notifications: more episodes aired than one check can read")

        aired: dict[int, list[dict[str, Any]]] = {}
        for entry in entries:
            aired.setdefault(entry["media"].get("id"), []).append(entry)

        sent = 0
        for user_id, anime_id, _title, added_at, adult in subscriptions:
            # Only episodes that aired after the person asked for them.
            mine = [e for e in aired.get(anime_id, []) if e["airingAt"] >= added_at]
            if not mine:
                continue
            latest = max(mine, key=lambda e: e["episode"])
            media = latest["media"]
            total = media.get("episodes")
            final = isinstance(total, int) and total > 0 and latest["episode"] >= total
            notice = build_notice(
                media, [e["episode"] for e in mine], latest["airingAt"], final=final, adult=adult
            )
            outcome = await self._send(user_id, notice)
            if outcome == "sent":
                sent += 1
            if outcome == "gone":
                await self.db.remove_user(user_id)
            elif final:
                await self.db.remove(user_id, anime_id)  # the show is over: nothing more to say
        await self.db.set_last_check(now)
        return sent

    async def run(self) -> None:
        """Look every few minutes, for ever. A failed look is logged and tried again next time."""
        await asyncio.sleep(self.start_delay)
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except AniListError as exc:
                log.warning("Notifications: skipped this check (%s)", exc)
            except Exception:
                log.exception("Notifications: the check crashed; trying again later")
            await asyncio.sleep(self.every)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(NotifyCog(bot))

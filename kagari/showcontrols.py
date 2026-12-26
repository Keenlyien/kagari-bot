"""The controls under a show's card: add it to your watchlist, ask for episode messages.

Used by /anime (and every card opened from it), /recommend and /nsfw. A view that has a
`media` (the show on the card) and a `cog` with the `bot` uses `ShowControls`; whoever presses a
control changes their own list, and the answer is private to them.
"""

from typing import Any

import discord

from kagari.db import COMPLETED, MAX_ITEMS, MAX_NOTIFY, PLANNING
from kagari.embeds import display_title
from kagari.showlabels import STATUS_EMOJI, STATUS_NAMES, named, safe

ENDED = ("FINISHED", "CANCELLED")  # nothing more will air, so there is nothing to message about

Json = dict[str, Any]


class StatusSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="Add to my watchlist as…",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label=STATUS_NAMES[s], value=s, emoji=STATUS_EMOJI[s])
                for s in STATUS_NAMES
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view.add_to_watchlist(interaction, self.values[0])


class NotifyButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Notify me", emoji="🔔", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        await self.view.add_notify(interaction)


async def watchlist_reply(
    bot, user_id: int, media: Json, status: str, *, adult: bool = False
) -> str:
    """Add the show to the person's watchlist and say what happened."""
    chosen = status if status in STATUS_NAMES else PLANNING
    year = media.get("seasonYear") or (media.get("startDate") or {}).get("year")
    outcome, item = await bot.watchlist.add(
        user_id, media["id"], display_title(media.get("title")), year, chosen, adult=adult
    )
    if outcome == "full":
        return (
            f"Your watchlist is full ({MAX_ITEMS} shows). "
            "Remove one with `/watchlist remove` first."
        )
    if outcome == "exists":
        return (
            f"{named(item)} is already on your watchlist as **{STATUS_NAMES[item.status]}**. "
            "Use `/watchlist set` to change it."
        )
    text = f"✅ Added {named(item)} to your watchlist as **{STATUS_NAMES[chosen]}**."
    if adult:
        return text + " It only shows in age-restricted channels."
    if chosen == COMPLETED:
        text += " Rate it with `/watchlist rate`."
    return text


async def notify_reply(bot, user_id: int, media: Json, *, adult: bool = False) -> str:
    """Ask for episode messages about the show and say what happened."""
    shown = display_title(media.get("title"))
    if media.get("status") in ENDED:
        return (
            f"**{safe(shown)}** has already finished airing, so there is nothing to "
            "message you about."
        )
    outcome = await bot.notify.add(user_id, media["id"], shown, adult=adult)
    if outcome == "full":
        return (
            f"You already get messages about {MAX_NOTIFY} shows, which is the most I can "
            "keep for one person. Remove one with `/notify remove` first."
        )
    if outcome == "exists":
        return f"You already get messages about **{safe(shown)}**."
    text = (
        f"🔔 I'll message you when a new episode of **{safe(shown)}** airs. "
        "Allow direct messages from server members, or I can't reach you. "
    )
    if adult:
        return (
            text + "The message has no cover image, because a direct message is not an "
            "age-restricted place. The times are the Japanese broadcast times."
        )
    return text + (
        "The times are the Japanese broadcast times, so a streaming service may have the "
        "episode later."
    )


class ShowControls:
    """Mixin for a discord.ui.View that shows one show.

    The view has `media` (the show on the card) and `cog` (whose `bot` holds the lists).
    `add_controls()` puts the dropdown and, for a show that still airs, the Notify button on it.
    """

    media: Json
    cog: Any
    adult = False  # True for /nsfw: the entries are marked adult and the texts say so

    def add_controls(self) -> None:
        self.add_item(StatusSelect())
        if self.media.get("status") not in ENDED:
            self.add_item(NotifyButton())

    async def _reply(self, interaction: discord.Interaction, text: str) -> None:
        await interaction.response.send_message(
            text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def add_to_watchlist(self, interaction: discord.Interaction, status: str) -> None:
        text = await watchlist_reply(
            self.cog.bot, interaction.user.id, self.media, status, adult=self.adult
        )
        await self._reply(interaction, text)

    async def add_notify(self, interaction: discord.Interaction) -> None:
        text = await notify_reply(self.cog.bot, interaction.user.id, self.media, adult=self.adult)
        await self._reply(interaction, text)

"""/random-char — a random anime character, with a Roll again button.

Each command draws its own random 1,000 from the bot's local list of the 5,000 most favourited
characters, and every Roll again of that message picks from those 1,000 only. The next command
draws a new 1,000 (some may repeat). Until the local list is built (the first ten minutes after
the very first start), the command rolls from the top 1,000 instead.

The card is /character's card, so the voice actors and their other roles work the same way.
"""

import functools
import logging
import random
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from kagari.anilist import RANDOM_CHARACTER_PAGES, AniListError, AniListNotFound
from kagari.characterpool import DECK_SIZE
from kagari.cogs.character import CharacterView
from kagari.errors import describe_error

log = logging.getLogger(__name__)

MAX_TRIES = 3  # pages to try when a page has nothing new, or a character has vanished
HEADER = "🎲 Random character"

Json = dict[str, Any]


class RollButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Roll again", emoji="🎲", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        await self.view.reroll(interaction)


class RandomCharacterView(CharacterView):
    """/character's card plus a Roll again button. `roll(seen)` finds the next character."""

    COMMAND = "/random-char"

    def __init__(self, anilist, owner_id: int, character: Json, roll, seen: set[int]):
        self.roll = roll
        self.seen = seen
        super().__init__(anilist, owner_id, [], character)
        self.seen.add(character["id"])

    def _rebuild(self) -> None:
        super()._rebuild()
        self.add_item(RollButton())

    def embed(self) -> discord.Embed:
        embed = super().embed()
        if self.in_search:  # still the rolled character, not one picked through Other roles
            embed.set_author(name=HEADER)
        return embed

    async def pick_character(
        self, interaction: discord.Interaction, character_id: int, *, via_matches: bool = True
    ) -> None:
        self.seen.add(character_id)
        await super().pick_character(interaction, character_id, via_matches=via_matches)

    async def reroll(self, interaction: discord.Interaction) -> None:
        if self.busy:  # a second press while the first roll is still loading
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()
            try:
                character = await self.roll(self.seen)
            except AniListError as exc:
                await interaction.followup.send(
                    describe_error(exc) or "I couldn't roll another character.", ephemeral=True
                )
                return
            if character is None:
                await interaction.followup.send(
                    "I couldn't find another character right now. Please try again.",
                    ephemeral=True,
                )
                return
            self.seen.add(character["id"])
            self.in_search = True
            self._show(character)
            await self.load_voiced()
            await interaction.edit_original_response(embed=self.embed(), view=self)
        finally:
            self.busy = False


class RandomCharacterCog(commands.Cog):
    def __init__(self, bot, rng: Optional[random.Random] = None):
        self.bot = bot
        self.rng = rng or random.Random()

    def new_deck(self) -> Optional[list[int]]:
        """A fresh random 1,000 of the 5,000 (None while the local list is not built yet)."""
        pool = getattr(self.bot, "characters", None)
        if pool is None or not pool.ready:
            return None
        return pool.draw(DECK_SIZE, self.rng)

    async def roll(self, seen: set[int], deck: Optional[list[int]] = None) -> Optional[Json]:
        """The next character, never one in `seen`. None when nothing could be found.

        With a `deck` (this command's 1,000), the next unseen id is taken from it. When it is used
        up, a new random 1,000 is drawn and the message starts afresh. Without a deck the top
        1,000 are used instead (see `roll_from_top`).
        """
        if deck is None:
            return await self.roll_from_top(seen)
        failures = 0
        while failures < MAX_TRIES:
            if not deck:
                fresh = self.new_deck()
                if not fresh:
                    return None
                deck.extend(fresh)
                seen.clear()  # a new set, so everyone in it may come up again
            character_id = deck.pop()
            if character_id in seen:  # opened through a voice actor's Other roles
                continue
            try:
                return await self.bot.anilist.get_character(character_id)
            except AniListNotFound:
                seen.add(character_id)  # gone from AniList, or only adult-only roles left
                failures += 1
        return None

    async def roll_from_top(self, seen: set[int]) -> Optional[Json]:
        """A random character from the top 1,000 by favourites, never one in `seen`.

        A random page of 50 is asked for (AniList keeps each page for an hour), then one
        character from it. None when nothing could be found after a few tries.
        """
        for _ in range(MAX_TRIES):
            page = self.rng.randint(1, RANDOM_CHARACTER_PAGES)
            candidates = [
                c for c in await self.bot.anilist.popular_characters(page) if c["id"] not in seen
            ]
            if not candidates:
                continue
            chosen = self.rng.choice(candidates)
            try:
                return await self.bot.anilist.get_character(chosen["id"])
            except AniListNotFound:
                seen.add(chosen["id"])  # gone from AniList, or only adult-only roles left
        return None

    @app_commands.command(
        name="random-char",
        description="Meet a random anime character from the most loved ones",
    )
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def random_char(self, interaction: discord.Interaction):
        await interaction.response.defer()
        seen: set[int] = set()
        deck = self.new_deck()  # this command's own random 1,000; None until the list is built
        roll = functools.partial(self.roll, deck=deck)
        character = await roll(seen)
        if character is None:
            await interaction.followup.send(
                "I couldn't find a character right now. Please try again in a moment."
            )
            return
        view = RandomCharacterView(self.bot.anilist, interaction.user.id, character, roll, seen)
        await view.load_voiced()
        view.message = await interaction.followup.send(embed=view.embed(), view=view, wait=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RandomCharacterCog(bot))

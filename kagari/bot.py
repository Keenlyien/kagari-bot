"""The bot object: opens the HTTP session, loads the command groups and syncs the slash commands."""

import asyncio
import logging
import math
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from kagari.anilist import AniListClient
from kagari.catalog import Catalog
from kagari.characterpool import CharacterPool
from kagari.check import check_suggestions
from kagari.config import Settings
from kagari.db import NotifyDB, StatsDB, WatchlistDB
from kagari.errors import describe_error

log = logging.getLogger(__name__)

EXTENSIONS = (
    "kagari.cogs.lookup",
    "kagari.cogs.recommend",
    "kagari.cogs.airing",
    "kagari.cogs.season",
    "kagari.cogs.character",
    "kagari.cogs.watchlist",
    "kagari.cogs.trivia",
    "kagari.cogs.compare",
    "kagari.cogs.studio",
    "kagari.cogs.top",
    "kagari.cogs.randomchar",
    "kagari.cogs.higherlower",
    "kagari.cogs.guesscharacter",
    "kagari.cogs.profile",
    "kagari.cogs.leaderboard",
    "kagari.cogs.vote",
    "kagari.cogs.notify",
)
NSFW_EXTENSION = "kagari.cogs.nsfw"  # loaded only when ENABLE_NSFW is true


class KagariBot(commands.Bot):
    def __init__(self, settings: Settings):
        # Default intents only: slash commands need no privileged intent (no Message Content).
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=discord.Intents.default(),
            help_command=None,
        )
        self.settings = settings
        self.session: Optional[aiohttp.ClientSession] = None
        self.anilist: Optional[AniListClient] = None
        self.catalog = Catalog(settings.data_dir / "catalog.json")
        self.characters = CharacterPool(settings.data_dir / "characters.json")
        self.watchlist = WatchlistDB(settings.data_dir / "watchlist.db")
        self.stats = StatsDB(settings.data_dir / "watchlist.db")  # same file: one thing to back up
        self.notify = NotifyDB(settings.data_dir / "watchlist.db")
        self._anilist_check: Optional[asyncio.Task] = None
        self._catalog_task: Optional[asyncio.Task] = None
        self._characters_task: Optional[asyncio.Task] = None
        self._notify_task: Optional[asyncio.Task] = None

    async def setup_hook(self) -> None:
        self.session = aiohttp.ClientSession()
        self.anilist = AniListClient(
            self.session, max_per_minute=self.settings.anilist_max_per_minute
        )
        self.catalog.load()  # the saved title list, if there is one: usable right away
        self.characters.load()  # likewise the saved character list
        for extension in EXTENSIONS:
            await self.load_extension(extension)
        if self.settings.enable_nsfw:
            await self.load_extension(NSFW_EXTENSION)
        self.tree.on_error = self.on_app_command_error
        await self._sync_commands()

    async def _sync_commands(self) -> None:
        try:
            if self.settings.guild_id:
                guild = discord.Object(id=self.settings.guild_id)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                log.info("Synced %d command(s) to server %s", len(synced), self.settings.guild_id)
            else:
                synced = await self.tree.sync()
                log.info("Synced %d command(s) globally (can take a while to appear)", len(synced))
        except discord.Forbidden:
            log.error(
                "Discord refused to register the commands. Check that GUILD_ID is correct, "
                "that the bot was invited to that server, and that the invite included "
                "the 'applications.commands' scope."
            )
            raise

    async def on_ready(self) -> None:
        log.info("Logged in as %s (id %s)", self.user, getattr(self.user, "id", "?"))
        if self._anilist_check is None:  # on_ready can fire again after a reconnect
            self._anilist_check = asyncio.create_task(self._check_anilist())
        if self._catalog_task is None and self.anilist is not None:
            self._catalog_task = asyncio.create_task(self._maintain_catalog())
        if self._characters_task is None and self.anilist is not None:
            self._characters_task = asyncio.create_task(self._maintain_characters())
        if self._notify_task is None:
            cog = self.get_cog("notify")
            if cog is not None:
                self._notify_task = asyncio.create_task(cog.run())

    async def _check_anilist(self) -> None:
        """Log whether AniList answers, and open the connection before the first user needs it."""
        if self.anilist is None:
            return
        result = await check_suggestions(self.anilist, "frieren")
        if result.ok and result.titles and not result.slow:
            log.info("AniList check: %s", result.summary())
        else:
            log.warning(
                "AniList check: %s. /anime suggestions may be empty or slow. "
                "Run `python -m kagari.check frieren` for details.",
                result.summary(),
            )

    async def _maintain_catalog(self) -> None:
        """Build the title list in the background (and refresh it weekly). Never stops the bot."""
        try:
            await self.catalog.maintain(self.anilist)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("The title list builder crashed; suggestions use AniList's search only.")

    async def _maintain_characters(self) -> None:
        """Build the character list in the background (refreshed weekly). Never stops the bot."""
        try:
            await self.characters.maintain(self.anilist)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("The character list builder crashed; /random-char uses the top 1,000.")

    async def close(self) -> None:
        for task in (
            self._anilist_check,
            self._catalog_task,
            self._characters_task,
            self._notify_task,
        ):
            if task is not None:
                task.cancel()
        if self.session is not None:
            await self.session.close()
        await super().close()

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        error = getattr(error, "original", error)
        if isinstance(error, app_commands.CommandOnCooldown):
            message = f"Slow down a little. Try again in {math.ceil(error.retry_after)}s."
        else:
            message = describe_error(error)
        if message is None:
            command = interaction.command.qualified_name if interaction.command else "unknown"
            log.error("Unhandled error in /%s", command, exc_info=error)
            message = "Something went wrong on my end. Please try again."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            log.warning("Could not deliver an error message to the user", exc_info=True)

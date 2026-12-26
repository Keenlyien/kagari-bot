"""/profile — a person's game stats and watchlist counts on one card."""

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from kagari.db import COMPLETED, PLANNING, WATCHING, GameStats, WatchItem
from kagari.errors import BotUserError
from kagari.gamelabels import GAME_COMMANDS, GAME_NAMES, percent

log = logging.getLogger(__name__)

NOT_LOADED = "couldn't be loaded right now"
STATUS_LABELS = ((WATCHING, "Watching"), (PLANNING, "Plan to watch"), (COMPLETED, "Completed"))


def game_line(game: str, stats: Optional[GameStats]) -> str:
    if stats is None or stats.played == 0:
        return f"Not played yet. Try {GAME_COMMANDS[game]}!"
    return (
        f"Best streak **{stats.best_streak}** · {stats.correct}/{stats.played} correct "
        f"({percent(stats.correct, stats.played)}%)"
    )


def watchlist_line(items: list[WatchItem]) -> str:
    if not items:
        return "Nothing on the watchlist yet. Try /watchlist add!"
    counts = {status: 0 for status, _ in STATUS_LABELS}
    for item in items:
        counts[item.status] = counts.get(item.status, 0) + 1
    parts = [f"{label} **{counts[status]}**" for status, label in STATUS_LABELS]
    line = " · ".join(parts)
    ratings = [item.rating for item in items if item.rating is not None]
    if ratings:
        line += f"\nAverage rating **{sum(ratings) / len(ratings):.1f}** ({len(ratings)} rated)"
    return line


def build_profile_embed(
    name: str,
    avatar_url: Optional[str],
    stats: dict[str, Optional[GameStats]],
    items: Optional[list[WatchItem]],
    failed_games: frozenset[str] = frozenset(),
) -> discord.Embed:
    """The card. `items` is None when the watchlist could not be read."""
    embed = discord.Embed(title=f"{name}'s profile", color=0x5865F2)  # titles show no markdown
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)
    for game, label in GAME_NAMES.items():
        value = f"Stats {NOT_LOADED}." if game in failed_games else game_line(game, stats.get(game))
        embed.add_field(name=label, value=value, inline=False)
    watch = f"The watchlist {NOT_LOADED}." if items is None else watchlist_line(items)
    embed.add_field(name="📺 Watchlist", value=watch, inline=False)
    return embed


class ProfileCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def load(self, user_id: int):
        """Everything the card needs. One part failing leaves a note there, not a broken card."""
        stats: dict[str, Optional[GameStats]] = {}
        failed: set[str] = set()
        for game in GAME_NAMES:
            try:
                stats[game] = await self.bot.stats.get(user_id, game)
            except BotUserError as exc:
                log.warning("Could not read %s stats for %s: %s", game, user_id, exc)
                failed.add(game)
        try:
            # Adult entries (added from /nsfw) are never counted on a public card.
            items: Optional[list[WatchItem]] = [
                i for i in await self.bot.watchlist.items(user_id) if not i.adult
            ]
        except BotUserError as exc:
            log.warning("Could not read the watchlist of %s: %s", user_id, exc)
            items = None
        return stats, items, frozenset(failed)

    @app_commands.command(
        name="profile", description="Your game stats and watchlist (or another member's)"
    )
    @app_commands.describe(user="Whose profile to show (yours if left empty)")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def profile(self, interaction: discord.Interaction, user: Optional[discord.User] = None):
        target = user or interaction.user
        if target.bot:
            await interaction.response.send_message(
                "Bots don't play games or keep a watchlist.", ephemeral=True
            )
            return
        await interaction.response.defer()
        stats, items, failed = await self.load(target.id)
        embed = build_profile_embed(
            target.display_name, target.display_avatar.url, stats, items, failed
        )
        await interaction.followup.send(
            embed=embed, allowed_mentions=discord.AllowedMentions.none()
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ProfileCog(bot))

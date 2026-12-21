"""/leaderboard — the best streaks of everyone who has played a game with the bot."""

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown

from kagari.db import TRIVIA, GameStats
from kagari.errors import BotUserError
from kagari.gamelabels import GAME_COMMANDS, GAME_NAMES, percent

log = logging.getLogger(__name__)

SIZE = 10
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}
UNKNOWN_PLAYER = "Unknown player"
GAME_CHOICES = [
    app_commands.Choice(name=label.split(" ", 1)[1], value=game)
    for game, label in GAME_NAMES.items()
]


def board_line(place: int, name: str, stats: GameStats) -> str:
    safe = escape_markdown(name, as_needed=True)
    return (
        f"{MEDALS.get(place, f'**{place}.**')} **{safe}** · best streak {stats.best_streak} · "
        f"{stats.correct}/{stats.played} correct ({percent(stats.correct, stats.played)}%)"
    )


def build_board_embed(
    game: str,
    rows: list[tuple[str, GameStats]],
    *,
    yours: Optional[str] = None,
) -> discord.Embed:
    """`rows` are (display name, stats) in rank order; `yours` says where the viewer stands."""
    embed = discord.Embed(title=f"🏆 {GAME_NAMES[game]} leaderboard", color=0xF1C40F)
    if not rows:
        embed.description = f"Nobody has a streak yet. Be the first with {GAME_COMMANDS[game]}!"
        return embed
    lines = [board_line(place, name, stats) for place, (name, stats) in enumerate(rows, start=1)]
    if yours:
        lines += ["", yours]
    embed.description = "\n".join(lines)
    embed.set_footer(text="Ranked by best streak, then by correct answers")
    return embed


class LeaderboardCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def name_of(self, user_id: int) -> str:
        user = self.bot.get_user(user_id)
        if user is None:
            try:
                user = await self.bot.fetch_user(user_id)
            except discord.HTTPException:  # deleted account, or Discord is not answering
                return UNKNOWN_PLAYER
        return user.display_name

    @app_commands.command(
        name="leaderboard", description="The best streaks of everyone who has played"
    )
    @app_commands.describe(game="Which game's board to show (Trivia if left empty)")
    @app_commands.choices(game=GAME_CHOICES)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def leaderboard(self, interaction: discord.Interaction, game: str = TRIVIA):
        await interaction.response.defer()
        top = await self.bot.stats.top(game, SIZE, min_streak=1)
        rows = [(await self.name_of(user_id), stats) for user_id, stats in top]
        yours = None
        if interaction.user.id not in {user_id for user_id, _ in top}:
            try:
                rank = await self.bot.stats.rank(interaction.user.id, game)
            except BotUserError as exc:
                log.warning("Could not look up the rank of %s: %s", interaction.user.id, exc)
                rank = None
            if rank:
                yours = f"You are **#{rank[0]}** of {rank[1]} players."
        await interaction.followup.send(
            embed=build_board_embed(game, rows, yours=yours),
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(LeaderboardCog(bot))

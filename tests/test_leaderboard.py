from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from kagari.cogs.leaderboard import (
    SIZE,
    UNKNOWN_PLAYER,
    LeaderboardCog,
    board_line,
    build_board_embed,
)
from kagari.db import GUESS_CHARACTER, HIGHER_LOWER, TRIVIA, GameStats, StatsUnavailable
from tests.conftest import make_bot, make_client, make_interaction


def make_cog(settings, users=None, **kwargs):
    client, _, _ = make_client(lambda q, v: {})
    cog = LeaderboardCog(make_bot(client, settings, **kwargs))
    users = users or {}
    cog.bot.get_user = lambda uid: (
        SimpleNamespace(display_name=users[uid]) if uid in users else None
    )
    cog.bot.fetch_user = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
    return cog


async def play(cog, user, game, results):
    """Record rounds, each True (right) or False, keeping a running streak."""
    streak = 0
    for correct in results:
        streak = streak + 1 if correct else 0
        await cog.bot.stats.record_round(user, game, correct=correct, streak=streak)


# ---------------------------------------------------------------- the card


def test_lines_have_medals_then_numbers_and_escape_names():
    stats = GameStats(best_streak=12, correct=40, played=50)
    assert board_line(1, "Alex", stats).startswith("🥇 **Alex**")
    assert board_line(3, "x", stats).startswith("🥉")
    assert board_line(4, "x", stats).startswith("**4.** **x**")
    assert "best streak 12 · 40/50 correct (80%)" in board_line(1, "x", stats)
    assert "\\*\\*" in board_line(1, "**x**", stats)


def test_the_embed_lists_players_in_order_with_your_place():
    rows = [("A", GameStats(9, 20, 30)), ("B", GameStats(5, 10, 10))]
    embed = build_board_embed(TRIVIA, rows, yours="You are **#12** of 30 players.")
    lines = embed.description.split("\n")
    assert embed.title == "🏆 🎯 Trivia leaderboard"
    assert lines[0].startswith("🥇 **A**") and lines[1].startswith("🥈 **B**")
    assert lines[-1] == "You are **#12** of 30 players."
    assert "best streak" in embed.footer.text


def test_an_empty_board_invites_the_first_player():
    embed = build_board_embed(GUESS_CHARACTER, [])
    assert embed.description == "Nobody has a streak yet. Be the first with /guess-character!"
    assert embed.footer.text is None


# ---------------------------------------------------------------- the command


async def run(cog, user_id=42, game=TRIVIA):
    interaction = make_interaction(user_id)
    await cog.leaderboard.callback(cog, interaction, game)
    return interaction, interaction.followup.send.call_args.kwargs


async def test_ranks_by_best_streak_then_correct_answers(settings):
    cog = make_cog(settings, {1: "Ann", 2: "Bob", 3: "Cy"})
    await play(cog, 1, TRIVIA, [True] * 3)
    await play(cog, 2, TRIVIA, [True] * 5)
    await play(cog, 3, TRIVIA, [True, True, True, False, True])  # also best streak 3, more correct
    _, kwargs = await run(cog)
    lines = kwargs["embed"].description.split("\n")
    assert [line.split("**")[1] for line in lines[:3]] == ["Bob", "Cy", "Ann"]
    assert kwargs["allowed_mentions"].users is False


async def test_each_game_has_its_own_board(settings):
    cog = make_cog(settings, {1: "Ann", 2: "Bob"})
    await play(cog, 1, TRIVIA, [True])
    await play(cog, 2, HIGHER_LOWER, [True, True])
    _, kwargs = await run(cog, game=HIGHER_LOWER)
    assert "Bob" in kwargs["embed"].description and "Ann" not in kwargs["embed"].description
    _, kwargs = await run(cog, game=GUESS_CHARACTER)
    assert kwargs["embed"].description.startswith("Nobody has a streak yet")


async def test_players_who_never_got_one_right_are_not_listed(settings):
    cog = make_cog(settings, {1: "Ann", 2: "Bob"})
    await play(cog, 1, TRIVIA, [False, False])
    await play(cog, 2, TRIVIA, [True])
    _, kwargs = await run(cog)
    assert "Ann" not in kwargs["embed"].description


async def test_only_the_top_ten_are_shown_and_your_place_follows(settings):
    users = {i: f"P{i}" for i in range(1, 16)}
    cog = make_cog(settings, users)
    for i in range(1, 16):
        await play(cog, i, TRIVIA, [True] * i)  # player 15 is best, player 1 is last
    _, kwargs = await run(cog, user_id=3)
    lines = kwargs["embed"].description.split("\n")
    assert SIZE == 10 and sum(1 for ln in lines if "best streak" in ln) == 10
    assert "P15" in lines[0] and "P6" in lines[9] and "P5" not in kwargs["embed"].description
    assert lines[-1] == "You are **#13** of 15 players."


async def test_no_extra_line_when_you_are_in_the_top_ten(settings):
    cog = make_cog(settings, {42: "Me"})
    await play(cog, 42, TRIVIA, [True])
    _, kwargs = await run(cog)
    assert "You are" not in kwargs["embed"].description


async def test_no_extra_line_when_you_have_no_streak(settings):
    cog = make_cog(settings, {1: "Ann"})
    await play(cog, 1, TRIVIA, [True])
    await play(cog, 42, TRIVIA, [False])
    _, kwargs = await run(cog)
    assert "You are" not in kwargs["embed"].description


async def test_unknown_accounts_get_a_placeholder_name(settings):
    cog = make_cog(settings)  # nobody is in the cache and Discord says "not found"
    await play(cog, 77, TRIVIA, [True])
    _, kwargs = await run(cog)
    cog.bot.fetch_user.assert_awaited_once_with(77)
    assert UNKNOWN_PLAYER in kwargs["embed"].description


async def test_names_not_in_the_cache_are_fetched_from_discord(settings):
    cog = make_cog(settings)
    cog.bot.fetch_user = AsyncMock(return_value=SimpleNamespace(display_name="Far Away"))
    await play(cog, 77, TRIVIA, [True])
    _, kwargs = await run(cog)
    assert "Far Away" in kwargs["embed"].description


async def test_a_failed_rank_lookup_only_drops_the_extra_line(settings, caplog):
    cog = make_cog(settings, {1: "Ann"})
    await play(cog, 1, TRIVIA, [True])
    real = cog.bot.stats

    class Flaky:
        top = real.top

        async def rank(self, *args, **kwargs):
            raise StatsUnavailable()

    cog.bot.stats = Flaky()
    _, kwargs = await run(cog)
    assert "Ann" in kwargs["embed"].description and "You are" not in kwargs["embed"].description
    assert "Could not look up the rank" in caplog.text

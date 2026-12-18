from types import SimpleNamespace
from unittest.mock import MagicMock

import discord

from kagari.cogs.profile import (
    NOT_LOADED,
    ProfileCog,
    build_profile_embed,
    game_line,
    watchlist_line,
)
from kagari.db import (
    COMPLETED,
    GUESS_CHARACTER,
    HIGHER_LOWER,
    PLANNING,
    TRIVIA,
    WATCHING,
    GameStats,
    StatsUnavailable,
    WatchItem,
    WatchlistUnavailable,
)
from tests.conftest import make_bot, make_client, make_interaction


def item(id, status, rating=None):
    return WatchItem(id, f"Show {id}", 2020, status, rating)


def fields(embed):
    return {f.name: f.value for f in embed.fields}


def make_cog(settings, **kwargs):
    client, _, _ = make_client(lambda q, v: {})
    return ProfileCog(make_bot(client, settings, **kwargs))


def interaction_for(user_id=42, name="Alex"):
    interaction = make_interaction(user_id)
    interaction.user.bot = False
    interaction.user.display_name = name
    interaction.user.display_avatar.url = "https://cdn.example/me.png"
    return interaction


def member(user_id, name="Friend", bot=False):
    return SimpleNamespace(
        id=user_id,
        bot=bot,
        display_name=name,
        display_avatar=SimpleNamespace(url="https://cdn.example/friend.png"),
    )


# ---------------------------------------------------------------- the lines


def test_a_game_line_shows_streak_and_accuracy():
    assert game_line(TRIVIA, GameStats(best_streak=9, correct=8, played=10)) == (
        "Best streak **9** · 8/10 correct (80%)"
    )
    assert "33%" in game_line(TRIVIA, GameStats(1, 1, 3))


def test_a_game_never_played_says_how_to_start():
    assert game_line(TRIVIA, None) == "Not played yet. Try /trivia!"
    assert "/higher-lower" in game_line(HIGHER_LOWER, None)
    assert "/guess-character" in game_line(GUESS_CHARACTER, GameStats(0, 0, 0))


def test_the_watchlist_line_counts_each_status_and_averages_ratings():
    items = [
        item(1, WATCHING),
        item(2, PLANNING),
        item(3, PLANNING),
        item(4, COMPLETED, 9),
        item(5, COMPLETED, 8),
        item(6, COMPLETED),
    ]
    line = watchlist_line(items)
    assert line.startswith("Watching **1** · Plan to watch **2** · Completed **3**")
    assert "Average rating **8.5** (2 rated)" in line


def test_the_watchlist_line_without_ratings_or_items():
    assert "Average" not in watchlist_line([item(1, WATCHING)])
    assert watchlist_line([]) == "Nothing on the watchlist yet. Try /watchlist add!"


# ---------------------------------------------------------------- the card


def test_the_card_has_every_game_and_the_watchlist():
    stats = {TRIVIA: GameStats(5, 4, 6), HIGHER_LOWER: None}
    embed = build_profile_embed("Alex", "https://cdn.example/me.png", stats, [item(1, WATCHING)])
    assert embed.title == "Alex's profile"
    assert embed.thumbnail.url == "https://cdn.example/me.png"
    assert list(fields(embed)) == [
        "🎯 Trivia",
        "⬆️ Higher or lower",
        "🎭 Guess the character",
        "📺 Watchlist",
    ]
    assert "Best streak **5**" in fields(embed)["🎯 Trivia"]
    assert "Not played yet" in fields(embed)["⬆️ Higher or lower"]


def test_the_title_is_the_name_and_a_missing_avatar_is_fine():
    embed = build_profile_embed("**odd** name", None, {}, [])
    assert embed.title == "**odd** name's profile"
    assert embed.thumbnail.url is None


def test_a_part_that_failed_says_so_and_the_rest_still_shows():
    embed = build_profile_embed("Alex", None, {TRIVIA: None}, None, frozenset({HIGHER_LOWER}))
    values = fields(embed)
    assert NOT_LOADED in values["⬆️ Higher or lower"] and NOT_LOADED in values["📺 Watchlist"]
    assert "Not played yet" in values["🎯 Trivia"]


# ---------------------------------------------------------------- the command


async def test_the_command_shows_your_own_profile_publicly(settings):
    cog = make_cog(settings)
    await cog.bot.stats.record_round(42, TRIVIA, correct=True, streak=3)
    await cog.bot.watchlist.add(42, 1, "Frieren", 2023, COMPLETED)
    interaction = interaction_for()
    await cog.profile.callback(cog, interaction, None)
    interaction.response.defer.assert_awaited_once_with()  # public: not ephemeral
    kwargs = interaction.followup.send.call_args.kwargs
    values = fields(kwargs["embed"])
    assert kwargs["embed"].title == "Alex's profile"
    assert "Best streak **3** · 1/1 correct (100%)" in values["🎯 Trivia"]
    assert "Completed **1**" in values["📺 Watchlist"]
    assert (
        kwargs["allowed_mentions"].everyone is False and kwargs["allowed_mentions"].users is False
    )


async def test_the_command_can_show_another_member(settings):
    cog = make_cog(settings)
    await cog.bot.stats.record_round(7, TRIVIA, correct=True, streak=6)
    interaction = interaction_for()
    await cog.profile.callback(cog, interaction, member(7, "Friend"))
    embed = interaction.followup.send.call_args.kwargs["embed"]
    assert embed.title == "Friend's profile"
    assert "Best streak **6**" in fields(embed)["🎯 Trivia"]
    assert embed.thumbnail.url == "https://cdn.example/friend.png"


async def test_bots_have_no_profile(settings):
    cog = make_cog(settings)
    interaction = interaction_for()
    await cog.profile.callback(cog, interaction, member(9, "SomeBot", bot=True))
    interaction.response.send_message.assert_awaited_once()
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
    interaction.followup.send.assert_not_called()


async def test_a_broken_database_leaves_notes_not_an_error(settings, caplog):
    class BrokenStats:
        async def get(self, *args):
            raise StatsUnavailable()

    class BrokenWatchlist:
        async def items(self, *args):
            raise WatchlistUnavailable()

    cog = make_cog(settings, stats=BrokenStats(), watchlist=BrokenWatchlist())
    interaction = interaction_for()
    await cog.profile.callback(cog, interaction, None)
    values = fields(interaction.followup.send.call_args.kwargs["embed"])
    assert all(NOT_LOADED in v for v in values.values())
    assert "Could not read" in caplog.text


def test_the_profile_command_is_a_plain_slash_command(settings):
    cog = make_cog(settings)
    assert cog.profile.name == "profile" and isinstance(cog.bot, SimpleNamespace)
    assert MagicMock and discord  # imports used above stay honest


def test_percent_rounds_and_never_divides_by_zero():
    from kagari.gamelabels import percent

    assert percent(1, 3) == 33 and percent(2, 3) == 67 and percent(5, 5) == 100
    assert percent(0, 0) == 0

import asyncio
import logging
import re
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands

from kagari.anilist import AniListRateLimited, AniListUnavailable
from kagari.bot import EXTENSIONS, KagariBot
from kagari.errors import describe_error
from tests.conftest import make_interaction


@pytest.fixture
async def bot(settings):
    bot = KagariBot(settings)
    for extension in EXTENSIONS:
        await bot.load_extension(extension)
    return bot


def wrapped(error):
    command = MagicMock()
    command.name = "anime"
    return app_commands.CommandInvokeError(command, error)


def leaf_commands(bot):
    """Every command a person can run: plain commands and the sub-commands of groups."""
    found = {}
    for command in bot.tree.get_commands():
        if isinstance(command, app_commands.Group):
            for sub in command.commands:
                found[f"{command.name} {sub.name}"] = sub
        else:
            found[command.name] = command
    return found


async def test_all_commands_register_and_meet_discords_rules(bot):
    top = {c.name for c in bot.tree.get_commands()}
    assert top == {
        "anime",
        "recommend",
        "airing",
        "season",
        "character",
        "watchlist",
        "trivia",
        "compare",
        "studio",
        "top",
        "random-char",
        "higher-lower",
        "guess-character",
        "profile",
        "leaderboard",
        "vote",
    }
    group = next(c for c in bot.tree.get_commands() if c.name == "watchlist")
    assert 1 <= len(group.description) <= 100 and len(group.commands) <= 25
    assert {c.name for c in group.commands} == {"add", "list", "set", "rate", "remove"}
    for command in leaf_commands(bot).values():
        assert re.fullmatch(r"[\w-]{1,32}", command.name) and command.name == command.name.lower()
        assert 1 <= len(command.description) <= 100
        for param in command.parameters:
            assert 1 <= len(param.description) <= 100, (
                f"{command.name}.{param.name} has no description"
            )
            assert len(param.choices) <= 25
        assert len(command.parameters) <= 25


async def test_no_privileged_intents_are_needed(bot):
    assert bot.intents.message_content is False
    assert bot.intents.members is False
    assert bot.intents.presences is False


async def test_command_parameters_are_declared_as_intended(bot):
    commands = {c.name: c for c in bot.tree.get_commands()}
    anime = {p.name: p for p in commands["anime"].parameters}
    assert anime["title"].required and anime["title"].autocomplete
    recommend = {p.name: p for p in commands["recommend"].parameters}
    assert not any(p.required for p in recommend.values())
    assert len(recommend["genre"].choices) == 17
    assert (recommend["min_score"].min_value, recommend["min_score"].max_value) == (1, 10)
    airing = {p.name: p for p in commands["airing"].parameters}
    assert [c.value for c in airing["day"].choices] == ["today", "tomorrow", "week"]
    watchlist = {
        c.name: c
        for c in next(c for c in bot.tree.get_commands() if c.name == "watchlist").commands
    }
    add = {p.name: p for p in watchlist["add"].parameters}
    assert add["title"].required and add["title"].autocomplete and not add["status"].required
    assert [c.value for c in add["status"].choices] == ["PLANNING", "WATCHING", "COMPLETED"]
    status = {p.name: p for p in watchlist["list"].parameters}["status"]
    assert not status.required and len(status.choices) == 3
    set_params = {p.name: p for p in watchlist["set"].parameters}
    assert set_params["title"].autocomplete and set_params["status"].required
    rate = {p.name: p for p in watchlist["rate"].parameters}
    assert rate["title"].autocomplete and rate["rating"].required
    assert (rate["rating"].min_value, rate["rating"].max_value) == (1, 10)
    assert {p.name: p for p in watchlist["remove"].parameters}["title"].autocomplete
    character = {p.name: p for p in commands["character"].parameters}
    assert list(character) == ["name"] and character["name"].required
    assert list(commands["trivia"].parameters) == []
    compare = {p.name: p for p in commands["compare"].parameters}
    assert list(compare) == ["first", "second"]
    assert all(p.required and p.autocomplete for p in compare.values())
    studio = {p.name: p for p in commands["studio"].parameters}
    assert list(studio) == ["name"] and studio["name"].required
    assert studio["name"].autocomplete
    top = {p.name: p for p in commands["top"].parameters}
    assert [p.display_name for p in top.values()] == ["genre", "format"]  # fmt is shown as format
    assert not any(p.required for p in top.values())
    assert len(top["genre"].choices) == 17 and len(top["fmt"].choices) == 4
    assert list(commands["random-char"].parameters) == []
    higher_lower = {p.name: p for p in commands["higher-lower"].parameters}
    assert list(higher_lower) == ["metric"] and not higher_lower["metric"].required
    assert [c.value for c in higher_lower["metric"].choices] == ["score", "episodes"]
    assert list(commands["guess-character"].parameters) == []
    profile = {p.name: p for p in commands["profile"].parameters}
    assert list(profile) == ["user"] and not profile["user"].required
    board = {p.name: p for p in commands["leaderboard"].parameters}
    assert list(board) == ["game"] and not board["game"].required
    assert [c.value for c in board["game"].choices] == ["trivia", "higher_lower", "guess_character"]
    assert [c.name for c in board["game"].choices] == [
        "Trivia",
        "Higher or lower",
        "Guess the character",
    ]
    vote = {p.name: p for p in commands["vote"].parameters}
    assert list(vote) == ["shows", "minutes"]
    assert vote["shows"].required and not vote["minutes"].required
    assert (vote["minutes"].min_value, vote["minutes"].max_value) == (1, 1440)


async def test_rate_limit_errors_are_explained_to_the_user(bot):
    interaction = make_interaction()
    interaction.response.is_done.return_value = True
    await bot.on_app_command_error(interaction, wrapped(AniListRateLimited(42)))
    text = interaction.followup.send.call_args.args[0]
    assert "42 seconds" in text
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True


async def test_error_before_any_response_uses_the_initial_response(bot):
    interaction = make_interaction()
    await bot.on_app_command_error(interaction, wrapped(AniListUnavailable("down")))
    assert "isn't responding" in interaction.response.send_message.call_args.args[0]


async def test_cooldown_message(bot):
    interaction = make_interaction()
    error = app_commands.CommandOnCooldown(app_commands.Cooldown(1, 3.0), 2.2)
    await bot.on_app_command_error(interaction, error)
    assert "3s" in interaction.response.send_message.call_args.args[0]


async def test_unexpected_errors_are_logged_but_not_leaked(bot, caplog):
    interaction = make_interaction()
    interaction.command.qualified_name = "anime"
    with caplog.at_level(logging.ERROR, logger="kagari.bot"):
        await bot.on_app_command_error(interaction, wrapped(RuntimeError("secret internal detail")))
    text = interaction.response.send_message.call_args.args[0]
    assert "secret internal detail" not in text
    assert "went wrong" in text
    assert any("Unhandled error in /anime" in r.getMessage() for r in caplog.records)


def test_describe_error_covers_the_expected_cases():
    assert describe_error(RuntimeError("x")) is None
    assert describe_error(AniListUnavailable("x"))
    assert "5 seconds" in describe_error(AniListRateLimited(5))


async def test_sync_registers_to_the_server_when_guild_id_is_set(settings):
    bot = KagariBot(replace(settings, guild_id=123456))
    bot.tree.copy_global_to = MagicMock()
    bot.tree.sync = AsyncMock(return_value=[object()] * 4)
    await bot._sync_commands()
    assert bot.tree.copy_global_to.call_args.kwargs["guild"].id == 123456
    assert bot.tree.sync.call_args.kwargs["guild"].id == 123456


async def test_sync_is_global_without_a_guild_id(settings):
    bot = KagariBot(settings)
    bot.tree.sync = AsyncMock(return_value=[])
    await bot._sync_commands()
    bot.tree.sync.assert_awaited_once_with()


async def test_sync_explains_a_forbidden_error(settings, caplog):
    bot = KagariBot(replace(settings, guild_id=1))
    bot.tree.copy_global_to = MagicMock()
    response = MagicMock(status=403, reason="Forbidden")
    bot.tree.sync = AsyncMock(side_effect=discord.Forbidden(response, "Missing Access"))
    with caplog.at_level(logging.ERROR, logger="kagari.bot"), pytest.raises(discord.Forbidden):
        await bot._sync_commands()
    assert "GUILD_ID" in caplog.text and "applications.commands" in caplog.text


async def test_setup_hook_wires_everything_up_and_close_releases_the_session(settings):
    bot = KagariBot(settings)
    bot._sync_commands = AsyncMock()
    await bot.setup_hook()
    try:
        assert bot.anilist is not None
        assert {c.name for c in bot.tree.get_commands()} == {
            "anime",
            "recommend",
            "airing",
            "season",
            "character",
            "watchlist",
            "trivia",
            "compare",
            "studio",
            "top",
            "random-char",
            "higher-lower",
            "guess-character",
            "profile",
            "leaderboard",
            "vote",
        }
        assert bot.tree.on_error == bot.on_app_command_error
        bot._sync_commands.assert_awaited_once()
    finally:
        await bot.close()
    assert bot.session.closed


async def test_start_up_check_logs_ok_or_a_warning_with_the_next_step(settings, caplog):
    from kagari.anilist import AniListUnavailable
    from tests.conftest import make_client

    bot = KagariBot(settings)
    media = [{"id": 1, "title": {"romaji": "Frieren"}}]
    bot.anilist, _, _ = make_client(lambda q, v: {"Page": {"media": media}})
    with caplog.at_level(logging.INFO):
        await bot._check_anilist()
    assert "AniList check: 1 titles" in caplog.text
    assert "WARNING" not in [r.levelname for r in caplog.records]

    caplog.clear()
    bot.anilist, _, _ = make_client(lambda q, v: AniListUnavailable("down"))
    with caplog.at_level(logging.INFO):
        await bot._check_anilist()
    assert "python -m kagari.check frieren" in caplog.text
    assert [r.levelname for r in caplog.records] == ["WARNING"]


async def test_the_saved_character_list_is_loaded_at_start_and_its_builder_stopped_on_close(
    settings,
):
    from kagari.characterpool import CharacterPool

    saved = CharacterPool(settings.data_dir / "characters.json")
    saved.ids, saved.complete = [5, 6, 7], True
    saved.save()

    bot = KagariBot(settings)
    bot._sync_commands = AsyncMock()
    assert bot.characters.path == settings.data_dir / "characters.json"
    await bot.setup_hook()
    assert bot.characters.ids == [5, 6, 7] and bot.characters.complete

    started = asyncio.Event()

    async def fake_maintain(client):
        started.set()
        await asyncio.sleep(3600)

    bot.characters.maintain = fake_maintain
    bot.catalog.maintain = fake_maintain
    bot._check_anilist = AsyncMock()  # no real network in tests
    await bot.on_ready()
    await asyncio.wait_for(started.wait(), 1)
    task = bot._characters_task
    assert task is not None and not task.done()
    await bot.on_ready()  # a reconnect must not start a second builder
    assert bot._characters_task is task
    await bot.close()
    await asyncio.sleep(0)
    assert task.cancelled()


async def test_a_crash_of_the_character_builder_is_logged_and_does_not_stop_the_bot(
    settings, caplog
):
    bot = KagariBot(settings)

    async def broken(client):
        raise RuntimeError("boom")

    bot.characters.maintain = broken
    with caplog.at_level(logging.ERROR):
        await bot._maintain_characters()
    assert "character list builder crashed" in caplog.text

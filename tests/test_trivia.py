import asyncio
import random

import discord

from kagari.anilist import AniListUnavailable
from kagari.cogs.trivia import (
    MAX_CLUE_CHARS,
    AnswerButton,
    NextButton,
    StreakTracker,
    TriviaCog,
    TriviaView,
    build_question,
    make_clue,
)
from kagari.errors import TriviaUnavailable
from tests.conftest import make_bot, make_client, make_interaction, make_pool


def make_cog(settings, pool=None):
    pool = make_pool() if pool is None else pool
    client, session, _ = make_client(lambda q, v: {"Page": {"media": pool}})
    return TriviaCog(make_bot(client, settings)), session


async def start_round(cog, user_id=42):
    embed, view = await cog.new_round(user_id)
    view.message = make_interaction().followup.send.return_value
    return embed, view


# ---------------------------------------------------------------- question building


def test_clue_hides_every_title_and_spoiler():
    media = make_pool(1)[0]
    media["synonyms"] = ["Secret Alias"]
    media["description"] += " Also called Secret Alias. ~!Hidden twist!~"
    clue = make_clue(media)
    for banned in ("Series Number 0", "Secret Alias", "Hidden twist"):
        assert banned.lower() not in clue.lower()
    assert "▢▢▢" in clue
    assert len(clue) <= MAX_CLUE_CHARS


def test_question_has_four_distinct_options_including_the_answer():
    for seed in range(25):
        q = build_question(make_pool(), random.Random(seed))
        ids = [media_id for media_id, _ in q.options]
        labels = [label.casefold() for _, label in q.options]
        assert len(q.options) == 4 and len(set(ids)) == 4 and len(set(labels)) == 4
        assert q.answer_id in ids
        assert q.answer_title.lower() not in q.clue.lower()


def test_media_with_short_descriptions_are_never_the_answer():
    pool = make_pool(10)
    for media in pool[:9]:
        media["description"] = "Too short."
    q = build_question(pool, random.Random(1))
    assert q.answer_id == pool[9]["id"]


def test_no_question_when_the_page_cannot_make_one():
    assert build_question([], random.Random(1)) is None
    few = make_pool(3)  # not enough different titles for four options
    assert build_question(few, random.Random(1)) is None
    same = make_pool(10)
    for media in same:
        media["title"] = {"english": "Same Title", "romaji": "Same Title"}
    assert build_question(same, random.Random(1)) is None
    nothing_to_read = make_pool(10)
    for media in nothing_to_read:
        media["description"] = None
    assert build_question(nothing_to_read, random.Random(1)) is None


def test_button_labels_fit_discords_limit():
    pool = make_pool(10)
    for media in pool:
        media["title"]["english"] = media["title"]["english"] + " x" * 80
    q = build_question(pool, random.Random(3))
    assert all(0 < len(label) <= 80 for _, label in q.options)


def test_streak_tracker():
    streaks = StreakTracker()
    assert streaks.get(1) == (0, 0)
    assert streaks.record(1, True) == (1, 1)
    assert streaks.record(1, True) == (2, 2)
    assert streaks.record(1, False) == (0, 2)
    assert streaks.record(1, True) == (1, 2)
    assert streaks.get(2) == (0, 0)  # other people are separate


# ---------------------------------------------------------------- playing a round


async def test_command_posts_a_question_with_four_buttons(settings):
    cog, _ = make_cog(settings)
    interaction = make_interaction()
    await cog.trivia.callback(cog, interaction)
    kwargs = interaction.followup.send.call_args.kwargs
    assert kwargs["wait"] is True
    assert kwargs["embed"].title == "🎯 Guess the anime"
    view = kwargs["view"]
    assert view.message is interaction.followup.send.return_value
    assert len([c for c in view.children if isinstance(c, AnswerButton)]) == 4


async def test_a_correct_answer_turns_buttons_green_and_adds_next(settings):
    cog, _ = make_cog(settings)
    _, view = await start_round(cog)
    right = next(c for c in view.children if c.media_id == view.question.answer_id)
    interaction = make_interaction()

    await right.callback(interaction)

    kwargs = interaction.response.edit_message.call_args.kwargs
    assert kwargs["embed"].title == "✅ Correct!"
    assert right.style == discord.ButtonStyle.success
    answer_buttons = [c for c in view.children if isinstance(c, AnswerButton)]
    assert all(b.disabled for b in answer_buttons)
    assert any(isinstance(c, NextButton) and not c.disabled for c in view.children)
    assert cog.streaks.get(42) == (1, 1)


async def test_a_wrong_answer_shows_the_real_one_and_breaks_the_streak(settings):
    cog, _ = make_cog(settings)
    cog.streaks.record(42, True)
    _, view = await start_round(cog)
    wrong = next(c for c in view.children if c.media_id != view.question.answer_id)
    interaction = make_interaction()

    await wrong.callback(interaction)

    embed = interaction.response.edit_message.call_args.kwargs["embed"]
    assert embed.title == "❌ Not quite!"
    assert view.question.answer_title in embed.description
    assert wrong.style == discord.ButtonStyle.danger
    green = [
        c
        for c in view.children
        if isinstance(c, AnswerButton) and c.style == discord.ButtonStyle.success
    ]
    assert [c.media_id for c in green] == [view.question.answer_id]
    assert cog.streaks.get(42) == (0, 1)


async def test_a_second_click_after_answering_is_ignored(settings):
    cog, _ = make_cog(settings)
    _, view = await start_round(cog)
    wrong = next(c for c in view.children if c.media_id != view.question.answer_id)
    right = next(c for c in view.children if c.media_id == view.question.answer_id)
    await wrong.callback(make_interaction())
    late = make_interaction()
    await right.callback(late)  # arrives after the round is already decided
    late.response.edit_message.assert_not_awaited()
    late.response.defer.assert_awaited_once()
    assert cog.streaks.get(42) == (0, 0)  # the late "correct" click must not count


async def test_only_the_player_can_answer(settings):
    cog, _ = make_cog(settings)
    _, view = await start_round(cog, user_id=42)
    stranger = make_interaction(user_id=99)
    assert await view.interaction_check(stranger) is False
    assert stranger.response.send_message.call_args.kwargs["ephemeral"] is True
    assert await view.interaction_check(make_interaction(user_id=42)) is True


async def test_next_question_replaces_the_round(settings):
    cog, _ = make_cog(settings)
    _, view = await start_round(cog)
    await view.children[0].callback(make_interaction())
    next_button = next(c for c in view.children if isinstance(c, NextButton))
    interaction = make_interaction()

    await next_button.callback(interaction)

    kwargs = interaction.edit_original_response.call_args.kwargs
    assert kwargs["embed"].title == "🎯 Guess the anime"
    assert kwargs["view"] is not view
    assert kwargs["view"].message is interaction.message
    assert view.is_finished()


async def test_unanswered_round_times_out_and_resets_the_streak(settings):
    cog, _ = make_cog(settings)
    cog.streaks.record(42, True)
    _, view = await start_round(cog)

    await view.on_timeout()

    embed = view.message.edit.call_args.kwargs["embed"]
    assert embed.title == "⌛ Time's up!"
    assert all(c.disabled for c in view.children)
    assert cog.streaks.get(42) == (0, 1)


async def test_timeout_after_answering_only_disables_the_next_button(settings):
    cog, _ = make_cog(settings)
    _, view = await start_round(cog)
    await view.children[0].callback(make_interaction())
    streak_before = cog.streaks.get(42)

    await view.on_timeout()

    assert all(c.disabled for c in view.children)
    assert "embed" not in view.message.edit.call_args.kwargs
    assert cog.streaks.get(42) == streak_before


async def test_cannot_build_a_question_gives_a_friendly_error(settings):
    cog, _ = make_cog(settings, pool=[])
    try:
        await cog.new_round(42)
    except TriviaUnavailable as exc:
        assert "try again" in str(exc)
    else:
        raise AssertionError("expected TriviaUnavailable")


async def test_pressing_next_twice_only_starts_one_new_round(settings):
    cog, _ = make_cog(settings)
    _, view = await start_round(cog)
    await view.children[0].callback(make_interaction())
    next_button = next(c for c in view.children if isinstance(c, NextButton))
    first, second = make_interaction(), make_interaction()

    await asyncio.gather(next_button.callback(first), next_button.callback(second))

    edits = first.edit_original_response.await_count + second.edit_original_response.await_count
    assert edits == 1
    assert view.is_finished()


async def test_next_can_be_pressed_again_after_anilist_fails(settings):
    cog, session = make_cog(settings)
    question = build_question(make_pool(), random.Random(1))
    view = TriviaView(cog, 42, question)  # built directly, so nothing is cached yet
    view.message = make_interaction().followup.send.return_value
    await view.children[0].callback(make_interaction())
    next_button = next(c for c in view.children if isinstance(c, NextButton))

    session.handler = lambda q, v: AniListUnavailable("down")
    failed = make_interaction()
    await next_button.callback(failed)
    assert failed.followup.send.call_args.kwargs["ephemeral"] is True
    failed.edit_original_response.assert_not_awaited()
    assert view.advancing is False

    session.handler = lambda q, v: {"Page": {"media": make_pool()}}
    retry = make_interaction()
    await next_button.callback(retry)
    retry.edit_original_response.assert_awaited_once()


async def test_answers_form_a_two_by_two_grid_with_next_on_its_own_row(settings):
    cog, _ = make_cog(settings)
    _, view = await start_round(cog)
    assert [c.row for c in view.children] == [0, 0, 1, 1]
    await view.children[0].callback(make_interaction())
    assert next(c for c in view.children if isinstance(c, NextButton)).row == 2


# ---------------------------------------------------------------- saved streaks


async def test_answers_are_saved_to_the_database_after_the_reply(settings):
    from kagari.db import TRIVIA, GameStats

    cog, _ = make_cog(settings)
    _, view = await start_round(cog)
    right = next(c for c in view.children if c.media_id == view.question.answer_id)
    await right.callback(make_interaction())
    assert await cog.bot.stats.get(42, TRIVIA) == GameStats(1, 1, 1)
    _, view = await start_round(cog)
    wrong = next(c for c in view.children if c.media_id != view.question.answer_id)
    await wrong.callback(make_interaction())
    assert await cog.bot.stats.get(42, TRIVIA) == GameStats(1, 1, 2)


async def test_a_timed_out_round_is_saved_as_a_miss(settings):
    from kagari.db import TRIVIA, GameStats

    cog, _ = make_cog(settings)
    _, view = await start_round(cog)
    await view.on_timeout()
    assert await cog.bot.stats.get(42, TRIVIA) == GameStats(0, 0, 1)


async def test_a_broken_database_never_breaks_a_round(settings):
    from kagari.db import StatsUnavailable

    class Broken:
        async def record_round(self, *args, **kwargs):
            raise StatsUnavailable()

    cog, _ = make_cog(settings)
    cog.bot.stats = Broken()
    _, view = await start_round(cog)
    right = next(c for c in view.children if c.media_id == view.question.answer_id)
    interaction = make_interaction()
    await right.callback(interaction)
    assert interaction.response.edit_message.call_args.kwargs["embed"].title == "✅ Correct!"
    assert cog.streaks.get(42) == (1, 1)

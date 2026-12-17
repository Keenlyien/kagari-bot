import random
from unittest.mock import AsyncMock

import pytest

from kagari.anilist import AniListUnavailable
from kagari.catalog import Catalog, Entry
from kagari.cogs.higherlower import (
    NOT_READY,
    HigherLowerCog,
    HigherLowerView,
    build_round_embeds,
    can_play,
    pick_right,
    title_of,
    value_of,
    value_text,
)
from kagari.db import HIGHER_LOWER, StatsDB, StatsUnavailable
from tests.conftest import make_bot, make_client, make_interaction


def entry(id, score=80, episodes=12, fmt="TV", year=2020, name=None):
    return Entry(
        id=id,
        romaji=name or f"Show {id}",
        english=None,
        synonyms=(),
        year=year,
        format=fmt,
        genres=("Action",),
        score=score,
        episodes=episodes,
    )


def covers_handler(query, variables):
    ids = variables["ids"]
    return {
        "Page": {
            "media": [
                {"id": i, "isAdult": False, "coverImage": {"large": f"https://img.example/{i}.jpg"}}
                for i in ids
            ]
        }
    }


POOL = [entry(i, score=50 + i, episodes=i) for i in range(1, 11)]


def make_view(settings, pool=None, metric="score", seed=3, handler=covers_handler, **kwargs):
    client, session, _ = make_client(handler)
    stats = StatsDB(settings.data_dir / "watchlist.db")
    view = HigherLowerView(
        client, stats, 42, pool or POOL, metric, rng=random.Random(seed), **kwargs
    )
    view.session = session
    return view


def correct_button(view):
    """The button that answers the current round correctly."""
    higher = value_of(view.right, view.metric) > value_of(view.left, view.metric)
    return view.higher if higher else view.lower


def wrong_button(view):
    return view.lower if correct_button(view) is view.higher else view.higher


# ---------------------------------------------------------------- the pure pieces


def test_values_and_their_text():
    show = entry(1, score=84, episodes=24)
    assert value_of(show, "score") == 84 and value_of(show, "episodes") == 24
    assert value_of(entry(1, score=None, episodes=None), "score") == 0
    assert value_text(show, "score") == "⭐ 8.4/10"
    assert value_text(show, "episodes") == "📺 24 eps"
    assert value_text(entry(1, episodes=1), "episodes") == "📺 1 ep"
    assert value_text(entry(1, episodes=1500), "episodes") == "📺 1,500 eps"


def test_a_game_needs_two_different_numbers():
    assert can_play(POOL, "score")
    assert not can_play([entry(1), entry(2)], "score")  # same score
    assert not can_play([entry(1)], "score")
    assert not can_play([], "score")


def test_pick_right_never_returns_the_same_show_or_the_same_number():
    pool = [entry(1, score=80), entry(2, score=80), entry(3, score=70), entry(4, score=90)]
    rng = random.Random(0)
    for _ in range(200):
        right = pick_right(pool, "score", pool[0], set(), rng)
        assert right.id in (3, 4)


def test_pick_right_avoids_shows_already_seen_and_starts_over_when_all_were_seen():
    pool = [entry(1, score=50), entry(2, score=60), entry(3, score=70)]
    rng = random.Random(0)
    used = {2}
    assert all(pick_right(pool, "score", pool[0], used, rng).id == 3 for _ in range(20))
    used = {1, 2, 3}
    right = pick_right(pool, "score", pool[0], used, rng)
    assert right.id in (2, 3) and used == {1}  # cleared, keeping only the left show


def test_pick_right_with_nothing_to_compare_against_is_an_error():
    with pytest.raises(ValueError):
        pick_right([entry(1), entry(2)], "score", entry(1), set(), random.Random(0))


def test_titles_prefer_english():
    show = Entry(1, "Romaji", "English", (), 2020, "TV", (), 80, 12)
    assert title_of(show) == "English"
    assert title_of(entry(2, name="Only Romaji")) == "Only Romaji"


# ---------------------------------------------------------------- the card


def embeds(left, right, metric="score", state="asking", streak=2, best=5, covers=None):
    return build_round_embeds(
        left, right, metric, state=state, streak=streak, best=best, covers=covers or {}
    )


def test_asking_hides_the_second_number_and_shows_the_first():
    card = embeds(entry(1, score=84, name="Left"), entry(2, score=70, name="Right"))[0]
    assert "Does **Right** have a higher or lower AniList score than **Left**?" in card.description
    left, right = card.fields
    assert left.name == "Left" and left.value.startswith("⭐ 8.4/10")
    assert right.name == "Right" and right.value.startswith("❓") and "7.0" not in right.value
    assert "Streak 2 · Best 5" in card.footer.text


def test_the_card_shows_format_and_year_but_never_the_hidden_number():
    card = embeds(entry(1, fmt="MOVIE", year=2016), entry(2, fmt="TV", year=2011, score=71))[0]
    assert "Movie · 2016" in card.fields[0].value and "TV · 2011" in card.fields[1].value
    assert "71" not in str(card.to_dict()) and "7.1" not in str(card.to_dict())


def test_a_correct_answer_reveals_both_numbers_and_crowns_the_higher_one():
    card = embeds(
        entry(1, score=70, name="Left"), entry(2, score=84, name="Right"), state="correct"
    )[0]
    assert "✅ **Correct!**" in card.description and "⭐ 8.4/10 vs ⭐ 7.0/10" in card.description
    left, right = card.fields
    assert right.name == "🏆 Right" and left.name == "Left"
    assert right.value.startswith("⭐ 8.4/10")
    assert card.color.value == 0x57F287


def test_a_wrong_answer_ends_the_game_and_crowns_the_higher_one():
    card = embeds(
        entry(1, score=90, name="Left"), entry(2, score=84, name="Right"), state="wrong", streak=3
    )[0]
    assert "❌ **Not quite.**" in card.description and "**3** in a row" in card.description
    assert card.fields[0].name == "🏆 Left" and card.fields[1].name == "Right"
    assert card.color.value == 0xED4245


def test_the_episode_game_says_episodes():
    card = embeds(entry(1, episodes=12), entry(2, episodes=24), metric="episodes")[0]
    assert "number of episodes" in card.description and card.title.endswith("Episodes")
    assert card.fields[0].value.startswith("📺 12 eps")


def test_both_covers_sit_in_a_row_when_known_and_missing_ones_are_skipped():
    both = embeds(entry(1), entry(2), covers={1: "https://x/1.jpg", 2: "https://x/2.jpg"})
    assert len(both) == 2 and both[0].url == both[1].url
    assert both[0].image.url == "https://x/1.jpg" and both[1].image.url == "https://x/2.jpg"
    one = embeds(entry(1), entry(2), covers={2: "https://x/2.jpg"})
    assert len(one) == 1 and one[0].image.url == "https://x/2.jpg"
    assert len(embeds(entry(1), entry(2))) == 1


def test_markdown_in_titles_is_neutralised():
    card = embeds(entry(1, name="*Bold* _x_"), entry(2, name="**Loud**"))[0]
    assert card.fields[0].name.startswith("\\*Bold")
    assert "\\*\\*Loud\\*\\*" in card.description and "\\*Bold\\*" in card.description


# ---------------------------------------------------------------- playing


async def test_a_new_game_starts_with_two_different_shows_and_higher_lower_buttons(settings):
    view = make_view(settings)
    assert view.state == "asking" and view.streak == 0
    assert view.left.id != view.right.id and value_of(view.left, "score") != value_of(
        view.right, "score"
    )
    assert [c.label for c in view.children] == ["Higher", "Lower"]


async def test_the_covers_are_fetched_once_and_shown(settings):
    view = make_view(settings)
    await view.load_covers(view.left, view.right)
    assert set(view.covers) == {view.left.id, view.right.id}
    assert len(view.embeds()) == 2
    calls = len(view.session.calls)
    await view.load_covers(view.left, view.right)
    assert len(view.session.calls) == calls  # nothing new to ask


async def test_nothing_is_asked_for_when_every_cover_is_known(settings):
    view = make_view(settings)
    await view.load_covers(view.left, view.right)
    view.anilist = AsyncMock()
    await view.load_covers(view.left, view.right)
    await view.load_covers()
    view.anilist.get_media_by_ids.assert_not_called()


async def test_covers_failing_to_load_never_stops_the_game(settings):
    def broken(query, variables):
        return AniListUnavailable("down")

    view = make_view(settings, handler=broken)
    await view.load_covers(view.left, view.right)
    assert view.covers == {} and len(view.embeds()) == 1
    await view.load_covers(view.left, view.right)  # not retried on every round
    assert len(view.session.calls) == 1


async def test_a_right_answer_adds_to_the_streak_and_offers_next(settings):
    view = make_view(settings, best=1)
    click = make_interaction()
    await correct_button(view).callback(click)
    sent = click.response.edit_message.call_args.kwargs
    assert view.state == "correct" and view.streak == 1 and view.best == 1
    assert "✅" in sent["embeds"][0].description
    assert [c.label for c in view.children] == ["Next"]
    assert view.next_right is not None and view.next_right.id not in (view.left.id, view.right.id)


async def test_the_best_streak_follows_the_streak_when_it_beats_the_old_best(settings):
    view = make_view(settings, best=0)
    for expected in (1, 2, 3):
        await correct_button(view).callback(make_interaction())
        assert view.streak == expected and view.best == expected
        await view.next_button.callback(make_interaction())


async def test_a_streak_below_the_saved_best_never_lowers_it(settings):
    view = make_view(settings, best=5)
    await correct_button(view).callback(make_interaction())
    assert view.streak == 1 and view.best == 5
    await view.next_button.callback(make_interaction())
    await wrong_button(view).callback(make_interaction())
    await view.next_button.callback(make_interaction())  # play again
    await correct_button(view).callback(make_interaction())
    assert view.streak == 1 and view.best == 5


async def test_next_moves_the_second_show_to_the_left_and_hides_the_new_number(settings):
    view = make_view(settings)
    await correct_button(view).callback(make_interaction())
    old_right, upcoming = view.right, view.next_right
    click = make_interaction()
    await view.next_button.callback(click)
    assert view.left is old_right and view.right is upcoming and view.state == "asking"
    edited = click.edit_original_response.call_args.kwargs
    assert edited["embeds"][0].fields[1].value.startswith("❓")
    assert [c.label for c in view.children] == ["Higher", "Lower"]
    assert upcoming.id in view.covers  # fetched before the question was shown


async def test_a_wrong_answer_ends_the_game_and_play_again_starts_over(settings):
    view = make_view(settings)
    await correct_button(view).callback(make_interaction())
    await view.next_button.callback(make_interaction())
    click = make_interaction()
    await wrong_button(view).callback(click)
    assert view.state == "wrong" and view.streak == 1
    assert "**1** in a row" in click.response.edit_message.call_args.kwargs["embeds"][0].description
    assert [c.label for c in view.children] == ["Play again"]
    await view.next_button.callback(make_interaction())
    assert view.state == "asking" and view.streak == 0 and view.best == 1
    assert [c.label for c in view.children] == ["Higher", "Lower"]


async def test_the_shows_in_one_run_do_not_repeat_until_the_list_runs_out(settings):
    view = make_view(settings, seed=5)
    seen = [view.left.id, view.right.id]
    for _ in range(8):
        await correct_button(view).callback(make_interaction())
        await view.next_button.callback(make_interaction())
        seen.append(view.right.id)
    assert len(set(seen)) == len(seen) == 10


async def test_a_game_never_runs_dry(settings):
    pool = [entry(1, score=50), entry(2, score=60), entry(3, score=70)]
    view = make_view(settings, pool=pool)
    for _ in range(30):
        await correct_button(view).callback(make_interaction())
        await view.next_button.callback(make_interaction())
        assert view.left.id != view.right.id and view.state == "asking"
    assert view.streak == 30


async def test_a_second_press_on_an_answered_round_changes_nothing(settings):
    view = make_view(settings)
    await correct_button(view).callback(make_interaction())
    view.stats.record_round = AsyncMock()
    click = make_interaction()
    await view.higher.callback(click)  # the buttons are gone, but a late press can still arrive
    assert view.streak == 1 and view.state == "correct"
    click.response.defer.assert_awaited_once()
    click.response.edit_message.assert_not_called()
    view.stats.record_round.assert_not_called()


async def test_a_second_press_on_next_changes_nothing(settings):
    view = make_view(settings)
    await correct_button(view).callback(make_interaction())
    await view.next_button.callback(make_interaction())
    left, right = view.left, view.right
    click = make_interaction()
    await view.next_button.callback(click)
    assert (view.left, view.right) == (left, right)
    click.edit_original_response.assert_not_called()


async def test_next_still_works_if_the_next_show_was_not_ready(settings):
    view = make_view(settings)
    await correct_button(view).callback(make_interaction())
    view.next_right = None  # e.g. the message edit failed half-way
    await view.next_button.callback(make_interaction())
    assert view.state == "asking" and view.streak == 1


async def test_the_episode_game_judges_by_episodes(settings):
    view = make_view(settings, metric="episodes")
    right_more = view.right.episodes > view.left.episodes
    await (view.higher if right_more else view.lower).callback(make_interaction())
    assert view.state == "correct"


async def test_only_the_person_who_started_it_can_press_the_buttons(settings):
    view = make_view(settings)
    stranger = make_interaction(user_id=7)
    assert await view.interaction_check(stranger) is False
    assert "/higher-lower" in stranger.response.send_message.call_args.args[0]
    assert stranger.response.send_message.call_args.kwargs["ephemeral"] is True
    assert await view.interaction_check(make_interaction(user_id=42)) is True


async def test_timeout_disables_the_buttons(settings):
    view = make_view(settings)
    message = make_interaction().message
    message.edit = AsyncMock()
    view.message = message
    await view.on_timeout()
    assert all(c.disabled for c in view.children)
    message.edit.assert_awaited_once()


# ---------------------------------------------------------------- saved stats


async def test_every_answered_round_is_saved(settings):
    view = make_view(settings)
    await correct_button(view).callback(make_interaction())
    await view.next_button.callback(make_interaction())
    await correct_button(view).callback(make_interaction())
    await view.next_button.callback(make_interaction())
    await wrong_button(view).callback(make_interaction())
    stats = await view.stats.get(42, HIGHER_LOWER)
    assert (stats.best_streak, stats.correct, stats.played) == (2, 2, 3)


async def test_a_wrong_answer_is_saved_with_a_streak_of_zero(settings):
    view = make_view(settings)
    view.stats.record_round = AsyncMock()
    await correct_button(view).callback(make_interaction())
    await view.next_button.callback(make_interaction())
    await wrong_button(view).callback(make_interaction())
    calls = [c.kwargs for c in view.stats.record_round.call_args_list]
    assert calls == [
        {"correct": True, "streak": 1},
        {"correct": False, "streak": 0},
    ]
    assert all(c.args[:2] == (42, HIGHER_LOWER) for c in view.stats.record_round.call_args_list)


async def test_the_reply_goes_out_before_the_round_is_saved(settings):
    view = make_view(settings)
    order = []
    real = view.stats.record_round

    async def record(*args, **kwargs):
        order.append("saved")
        return await real(*args, **kwargs)

    view.stats.record_round = record
    click = make_interaction()
    click.response.edit_message = AsyncMock(side_effect=lambda **kw: order.append("replied"))
    await correct_button(view).callback(click)
    assert order == ["replied", "saved"]


async def test_a_database_problem_never_breaks_the_game(settings, caplog):
    view = make_view(settings)
    view.stats.record_round = AsyncMock(side_effect=StatsUnavailable())
    click = make_interaction()
    await correct_button(view).callback(click)
    assert view.state == "correct" and view.next_right is not None
    click.response.edit_message.assert_awaited_once()
    assert "Could not save a higher-lower round" in caplog.text


# ---------------------------------------------------------------- the command


def make_cog(settings, entries=POOL, ready=True, handler=covers_handler, seed=1):
    client, session, _ = make_client(handler)
    catalog = Catalog()
    catalog._set_entries(entries)
    catalog.complete = ready
    return HigherLowerCog(make_bot(client, settings, catalog=catalog), rng=random.Random(seed))


async def test_the_command_starts_a_game_with_covers_and_the_saved_best(settings):
    cog = make_cog(settings)
    await cog.bot.stats.record_round(42, HIGHER_LOWER, correct=True, streak=4)
    interaction = make_interaction()
    await cog.higher_lower.callback(cog, interaction, None)
    sent = interaction.followup.send.call_args.kwargs
    assert sent["wait"] is True and len(sent["embeds"]) == 2
    assert (
        "Best 4" in sent["embeds"][0].footer.text
        and "Higher or Lower: Score" in sent["embeds"][0].title
    )
    view = sent["view"]
    assert view.owner_id == 42 and view.message is not None and view.metric == "score"


async def test_the_metric_option_chooses_what_is_compared(settings):
    cog = make_cog(settings)
    interaction = make_interaction()
    await cog.higher_lower.callback(cog, interaction, "episodes")
    assert interaction.followup.send.call_args.kwargs["view"].metric == "episodes"
    interaction = make_interaction()
    await cog.higher_lower.callback(cog, interaction, "nonsense")
    assert interaction.followup.send.call_args.kwargs["view"].metric == "score"


async def test_a_game_with_a_broken_stats_file_still_starts(settings):
    cog = make_cog(settings)
    cog.bot.stats.get = AsyncMock(side_effect=StatsUnavailable())
    interaction = make_interaction()
    await cog.higher_lower.callback(cog, interaction, None)
    assert interaction.followup.send.call_args.kwargs["view"].best == 0


async def test_an_unfinished_title_list_gets_a_private_explanation(settings):
    cog = make_cog(settings, entries=POOL[:3], ready=False)
    interaction = make_interaction()
    await cog.higher_lower.callback(cog, interaction, None)
    interaction.response.send_message.assert_awaited_once_with(NOT_READY, ephemeral=True)
    interaction.followup.send.assert_not_called()


async def test_a_list_with_nothing_to_compare_gets_the_same_explanation(settings):
    cog = make_cog(settings, entries=[entry(1), entry(2)])  # same score
    interaction = make_interaction()
    await cog.higher_lower.callback(cog, interaction, None)
    interaction.response.send_message.assert_awaited_once_with(NOT_READY, ephemeral=True)

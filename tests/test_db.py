import asyncio
import sqlite3

import pytest

from kagari import db as db_module
from kagari.db import (
    COMPLETED,
    GAMES,
    GUESS_CHARACTER,
    HIGHER_LOWER,
    PLANNING,
    SCHEMA_VERSION,
    TRIVIA,
    WATCHING,
    GameStats,
    StatsDB,
    StatsUnavailable,
    WatchItem,
    WatchlistDB,
    WatchlistUnavailable,
    sort_key,
)
from kagari.errors import describe_error


@pytest.fixture
def wl(tmp_path):
    return WatchlistDB(tmp_path / "data" / "watchlist.db")


async def fill(wl, user=1, *rows):
    for anime_id, title, status in rows:
        await wl.add(user, anime_id, title, 2020, status)


# ---------------------------------------------------------------- creating the file


async def test_the_file_and_its_folder_are_created_on_first_use(tmp_path):
    path = tmp_path / "does" / "not" / "exist" / "watchlist.db"
    wl = WatchlistDB(path)
    assert not path.exists()
    assert await wl.items(1) == []
    assert path.exists()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


async def test_lists_survive_a_restart(tmp_path):
    path = tmp_path / "watchlist.db"
    await WatchlistDB(path).add(1, 5, "Frieren", 2023, WATCHING)
    again = WatchlistDB(path)  # a new object, as after restarting the bot
    assert await again.items(1) == [WatchItem(5, "Frieren", 2023, WATCHING, None)]


# ---------------------------------------------------------------- adding and listing


async def test_add_then_get(wl):
    outcome, item = await wl.add(1, 5, "Frieren", 2023, PLANNING)
    assert outcome == "added" and item == WatchItem(5, "Frieren", 2023, PLANNING, None)
    assert await wl.get(1, 5) == item
    assert await wl.get(1, 6) is None


async def test_adding_a_show_twice_keeps_the_first_entry(wl):
    await wl.add(1, 5, "Frieren", 2023, WATCHING)
    outcome, item = await wl.add(1, 5, "Other title", 1999, COMPLETED)
    assert outcome == "exists" and item == WatchItem(5, "Frieren", 2023, WATCHING, None)
    assert await wl.items(1) == [item]


async def test_a_year_may_be_unknown(wl):
    await wl.add(1, 5, "Mystery", None, PLANNING)
    assert (await wl.get(1, 5)).year is None


async def test_titles_keep_every_character(wl):
    title = "葬送のフリーレン — “Frieren” 'quotes' \"double\" ; DROP TABLE watchlist; --"
    await wl.add(1, 5, title, 2023, PLANNING)
    assert (await wl.get(1, 5)).title == title
    assert len(await wl.items(1)) == 1  # nothing was injected


async def test_the_list_is_ordered_by_status_then_title_ignoring_case(wl):
    await fill(
        wl,
        1,
        (1, "zeta", COMPLETED),
        (2, "Beta", WATCHING),
        (3, "alpha", PLANNING),
        (4, "Alpha", WATCHING),
        (5, "gamma", PLANNING),
    )
    assert [i.title for i in await wl.items(1)] == ["Alpha", "Beta", "alpha", "gamma", "zeta"]


async def test_a_status_filter_returns_only_that_status(wl):
    await fill(wl, 1, (1, "A", WATCHING), (2, "B", PLANNING), (3, "C", WATCHING))
    assert [i.anime_id for i in await wl.items(1, WATCHING)] == [1, 3]
    assert [i.anime_id for i in await wl.items(1, COMPLETED)] == []


async def test_each_person_has_their_own_list(wl):
    await wl.add(1, 5, "Frieren", 2023, WATCHING)
    await wl.add(2, 5, "Frieren", 2023, COMPLETED)
    assert (await wl.get(1, 5)).status == WATCHING
    assert (await wl.get(2, 5)).status == COMPLETED
    assert await wl.remove(2, 5) is not None
    assert (await wl.get(1, 5)).status == WATCHING  # the other person's entry is untouched
    assert await wl.items(3) == []


async def test_very_large_discord_ids_are_stored(wl):
    big = 2**63 - 1
    await wl.add(big, 5, "Frieren", 2023, PLANNING)
    assert len(await wl.items(big)) == 1


async def test_a_full_list_refuses_more_shows(wl, monkeypatch):
    monkeypatch.setattr(db_module, "MAX_ITEMS", 3)
    await fill(wl, 1, (1, "A", PLANNING), (2, "B", PLANNING), (3, "C", PLANNING))
    assert await wl.add(1, 4, "D", 2020, PLANNING) == ("full", None)
    assert len(await wl.items(1)) == 3
    assert (await wl.add(1, 1, "A", 2020, PLANNING))[0] == "exists"  # even when full
    assert (await wl.add(2, 4, "D", 2020, PLANNING))[0] == "added"  # others are not affected


def test_sort_key_orders_like_the_list():
    items = [WatchItem(2, "b", None, COMPLETED, None), WatchItem(1, "a", None, WATCHING, None)]
    assert [i.anime_id for i in sorted(items, key=sort_key)] == [1, 2]


# ---------------------------------------------------------------- statuses and ratings


async def test_changing_status_returns_before_and_after(wl):
    await wl.add(1, 5, "Frieren", 2023, PLANNING)
    before, after = await wl.set_status(1, 5, WATCHING)
    assert before.status == PLANNING and after.status == WATCHING
    assert (await wl.get(1, 5)).status == WATCHING
    assert await wl.set_status(1, 99, WATCHING) is None


async def test_moving_a_rated_show_away_from_completed_clears_the_rating(wl):
    await wl.add(1, 5, "Frieren", 2023, COMPLETED)
    await wl.rate(1, 5, 9)
    before, after = await wl.set_status(1, 5, WATCHING)
    assert before.rating == 9 and after.rating is None
    assert (await wl.get(1, 5)).rating is None
    await wl.set_status(1, 5, COMPLETED)
    assert (await wl.get(1, 5)).rating is None  # it does not come back by itself


async def test_completed_to_completed_keeps_the_rating(wl):
    await wl.add(1, 5, "Frieren", 2023, COMPLETED)
    await wl.rate(1, 5, 9)
    before, after = await wl.set_status(1, 5, COMPLETED)
    assert after.rating == 9 and (await wl.get(1, 5)).rating == 9


async def test_rating_a_completed_show(wl):
    await wl.add(1, 5, "Frieren", 2023, COMPLETED)
    assert await wl.rate(1, 5, 8) == ("rated", WatchItem(5, "Frieren", 2023, COMPLETED, 8), None)
    outcome, item, previous = await wl.rate(1, 5, 10)
    assert (outcome, item.rating, previous) == ("rated", 10, 8)
    assert (await wl.get(1, 5)).rating == 10


async def test_only_completed_shows_can_be_rated(wl):
    await wl.add(1, 5, "Frieren", 2023, WATCHING)
    outcome, item, previous = await wl.rate(1, 5, 8)
    assert outcome == "not_completed" and item.status == WATCHING and previous is None
    assert (await wl.get(1, 5)).rating is None
    assert (await wl.rate(1, 99, 8))[0] == "missing"


@pytest.mark.parametrize("bad", [0, 11, -1, 100])
async def test_ratings_outside_1_to_10_are_refused(wl, bad):
    await wl.add(1, 5, "Frieren", 2023, COMPLETED)
    with pytest.raises(ValueError):
        await wl.rate(1, 5, bad)
    assert (await wl.get(1, 5)).rating is None


async def test_every_rating_from_1_to_10_is_accepted(wl):
    await wl.add(1, 5, "Frieren", 2023, COMPLETED)
    for rating in range(1, 11):
        assert (await wl.rate(1, 5, rating))[0] == "rated"


async def test_the_database_itself_refuses_a_rating_on_a_show_that_is_not_completed(wl):
    await wl.add(1, 5, "Frieren", 2023, WATCHING)
    with sqlite3.connect(wl.path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE watchlist SET rating = 5 WHERE anime_id = 5")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE watchlist SET status = 'COMPLETED', rating = 11")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE watchlist SET status = 'DROPPED'")


async def test_remove(wl):
    await wl.add(1, 5, "Frieren", 2023, PLANNING)
    removed = await wl.remove(1, 5)
    assert removed.title == "Frieren"
    assert await wl.get(1, 5) is None
    assert await wl.remove(1, 5) is None
    assert await wl.items(1) == []


# ---------------------------------------------------------------- many at once and failures


async def test_many_additions_at_once_all_land(wl):
    results = await asyncio.gather(*(wl.add(1, i, f"Show {i}", 2020, PLANNING) for i in range(30)))
    assert all(outcome == "added" for outcome, _ in results)
    assert len(await wl.items(1)) == 30


async def test_the_same_show_added_at_once_is_added_only_once(wl):
    results = await asyncio.gather(*(wl.add(1, 5, "Frieren", 2023, PLANNING) for _ in range(10)))
    assert sorted(outcome for outcome, _ in results) == ["added"] + ["exists"] * 9
    assert len(await wl.items(1)) == 1


async def test_an_unusable_database_path_gives_a_friendly_error(tmp_path, caplog):
    folder = WatchlistDB(tmp_path)  # a folder, not a file
    with pytest.raises(WatchlistUnavailable) as raised:
        await folder.items(1)
    assert str(tmp_path) not in str(raised.value)  # no file paths shown to users
    assert describe_error(raised.value) == str(raised.value)
    assert "couldn't read or save your watchlist" in str(raised.value)

    blocker = tmp_path / "file"
    blocker.write_text("x")
    under_a_file = WatchlistDB(blocker / "watchlist.db")  # the "folder" is really a file
    with pytest.raises(WatchlistUnavailable):
        await under_a_file.add(1, 5, "Frieren", 2023, PLANNING)


async def test_a_corrupt_file_gives_a_friendly_error(tmp_path):
    path = tmp_path / "watchlist.db"
    path.write_bytes(b"this is not a database" * 100)
    with pytest.raises(WatchlistUnavailable):
        await WatchlistDB(path).items(1)


async def test_a_failed_change_leaves_the_list_as_it_was(wl, monkeypatch):
    await wl.add(1, 5, "Frieren", 2023, WATCHING)

    def broken(conn, *args):
        conn.execute("UPDATE watchlist SET status = 'COMPLETED'")
        raise sqlite3.OperationalError("disk I/O error")

    with pytest.raises(WatchlistUnavailable):
        await wl._run(broken)
    assert (await wl.get(1, 5)).status == WATCHING  # the half-done change was rolled back


async def test_every_operation_takes_the_write_lock_so_changes_never_interleave(tmp_path):
    path = tmp_path / "watchlist.db"
    await WatchlistDB(path).add(1, 5, "Frieren", 2023, WATCHING)
    holder = sqlite3.connect(path)
    try:
        holder.execute("BEGIN IMMEDIATE")  # someone else is in the middle of a change
        patient = WatchlistDB(path, timeout=0.05)
        with pytest.raises(WatchlistUnavailable):
            await patient.items(1)  # even a read waits its turn, then gives up politely
        with pytest.raises(WatchlistUnavailable):
            await patient.add(1, 6, "Other", 2020, PLANNING)
    finally:
        holder.rollback()
        holder.close()
    assert [i.anime_id for i in await WatchlistDB(path).items(1)] == [5]


# ---------------------------------------------------------------- game stats


@pytest.fixture
def stats(tmp_path):
    return StatsDB(tmp_path / "data" / "watchlist.db")


async def test_nobody_has_stats_until_they_play(stats):
    assert await stats.get(1, TRIVIA) is None
    assert await stats.top(TRIVIA) == []


async def test_rounds_add_up_and_the_best_streak_only_goes_up(stats):
    await stats.record_round(1, TRIVIA, correct=True, streak=1)
    assert await stats.get(1, TRIVIA) == GameStats(best_streak=1, correct=1, played=1)
    await stats.record_round(1, TRIVIA, correct=True, streak=2)
    await stats.record_round(1, TRIVIA, correct=True, streak=3)
    await stats.record_round(1, TRIVIA, correct=False, streak=0)
    await stats.record_round(1, TRIVIA, correct=True, streak=1)
    assert await stats.get(1, TRIVIA) == GameStats(best_streak=3, correct=4, played=5)


async def test_each_person_and_each_game_is_counted_separately(stats):
    await stats.record_round(1, TRIVIA, correct=True, streak=4)
    await stats.record_round(2, TRIVIA, correct=False, streak=0)
    await stats.record_round(1, HIGHER_LOWER, correct=True, streak=1)
    assert await stats.get(1, TRIVIA) == GameStats(4, 1, 1)
    assert await stats.get(2, TRIVIA) == GameStats(0, 0, 1)
    assert await stats.get(1, HIGHER_LOWER) == GameStats(1, 1, 1)
    assert await stats.get(2, HIGHER_LOWER) is None


async def test_top_lists_the_best_streaks_then_most_correct_then_lowest_id(stats):
    for user, streak, rounds in ((5, 3, 1), (2, 7, 1), (9, 3, 4), (1, 3, 4), (4, 0, 2)):
        for n in range(rounds):
            await stats.record_round(user, TRIVIA, correct=True, streak=streak if n == 0 else 1)
    await stats.record_round(8, HIGHER_LOWER, correct=True, streak=99)  # another game
    top = await stats.top(TRIVIA)
    assert [user for user, _ in top] == [2, 1, 9, 5, 4]
    assert top[0][1] == GameStats(best_streak=7, correct=1, played=1)
    assert [user for user, _ in await stats.top(TRIVIA, limit=2)] == [2, 1]
    assert await stats.top(TRIVIA, limit=0) == []
    assert [user for user, _ in await stats.top(HIGHER_LOWER)] == [8]


async def test_stats_share_the_watchlist_file_and_both_survive_a_restart(tmp_path):
    path = tmp_path / "watchlist.db"
    await WatchlistDB(path).add(1, 5, "Frieren", 2023, WATCHING)
    await StatsDB(path).record_round(1, TRIVIA, correct=True, streak=2)
    assert [i.anime_id for i in await WatchlistDB(path).items(1)] == [5]
    assert await StatsDB(path).get(1, TRIVIA) == GameStats(2, 1, 1)


async def test_unknown_games_and_negative_streaks_are_refused(stats):
    with pytest.raises(ValueError):
        await stats.record_round(1, "chess", correct=True, streak=1)
    with pytest.raises(ValueError):
        await stats.record_round(1, TRIVIA, correct=True, streak=-1)
    assert GAMES == (TRIVIA, HIGHER_LOWER, GUESS_CHARACTER)


async def test_a_broken_stats_file_gives_a_friendly_error(tmp_path):
    path = tmp_path / "watchlist.db"
    path.write_bytes(b"this is not a database" * 100)
    stats = StatsDB(path)
    for call in (
        stats.get(1, TRIVIA),
        stats.top(TRIVIA),
        stats.record_round(1, TRIVIA, correct=True, streak=1),
    ):
        with pytest.raises(StatsUnavailable) as caught:
            await call
        assert "game stats" in describe_error(caught.value)


async def test_top_can_leave_out_people_without_a_streak(stats):
    await stats.record_round(1, TRIVIA, correct=False, streak=0)
    await stats.record_round(2, TRIVIA, correct=True, streak=1)
    assert [u for u, _ in await stats.top(TRIVIA)] == [2, 1]
    assert [u for u, _ in await stats.top(TRIVIA, min_streak=1)] == [2]
    assert await stats.top(TRIVIA, min_streak=5) == []


async def test_rank_follows_the_same_order_as_top(stats):
    rounds = {1: [(True, 1), (True, 2)], 2: [(True, 1), (True, 2), (True, 3)]}
    rounds[3] = [(True, 1), (True, 2)]  # same streak as 1, but also a later miss
    rounds[3] += [(False, 0), (True, 1)]
    for user, results in rounds.items():
        for correct, streak in results:
            await stats.record_round(user, TRIVIA, correct=correct, streak=streak)
    await stats.record_round(4, TRIVIA, correct=False, streak=0)
    order = [u for u, _ in await stats.top(TRIVIA, min_streak=1)]
    assert order == [2, 3, 1]
    for place, user in enumerate(order, start=1):
        assert await stats.rank(user, TRIVIA) == (place, 3)


async def test_rank_is_none_for_unranked_people_and_other_games(stats):
    await stats.record_round(1, TRIVIA, correct=True, streak=1)
    await stats.record_round(2, TRIVIA, correct=False, streak=0)
    assert await stats.rank(2, TRIVIA) is None  # no streak yet
    assert await stats.rank(3, TRIVIA) is None  # never played
    assert await stats.rank(1, HIGHER_LOWER) is None  # other game
    assert await stats.rank(2, TRIVIA, min_streak=0) == (2, 2)


async def test_ties_are_broken_by_user_id_so_every_place_is_different(stats):
    for user in (5, 4):
        await stats.record_round(user, TRIVIA, correct=True, streak=2)
    assert await stats.rank(4, TRIVIA) == (1, 2)
    assert await stats.rank(5, TRIVIA) == (2, 2)

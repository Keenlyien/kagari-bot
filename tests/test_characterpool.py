import asyncio
import json
import logging
import random

import pytest

from kagari import characterpool as pool_module
from kagari.anilist import AniListError, AniListRateLimited, AniListUnavailable
from kagari.characterpool import DECK_SIZE, MAX_PAGES, RESUME_WINDOW, CharacterPool
from tests.conftest import FakeClock


class FakeAniList:
    """Serves `pages` (lists of character dicts) through `character_page`, like the real client."""

    def __init__(self, pages, outcomes=None):
        self.pages = pages
        self.outcomes = list(outcomes or [])  # one per request: None = fine, else raised
        self.requested = []

    async def character_page(self, page):
        self.requested.append(page)
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if outcome is not None:
                raise outcome
        if page > len(self.pages):
            return [], False
        return self.pages[page - 1], page < len(self.pages)


class Sleeper:
    def __init__(self):
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)


def pages_of(count, size=3):
    return [[{"id": p * 100 + i} for i in range(size)] for p in range(1, count + 1)]


def filled(count=DECK_SIZE + 500, **kw):
    pool = CharacterPool(**kw)
    pool.ids = list(range(1, count + 1))
    pool.names = {i: f"Name {i}" for i in pool.ids}
    pool.complete = True
    return pool


def test_the_limits_are_five_thousand_characters_and_decks_of_a_thousand():
    assert MAX_PAGES * 50 == 5000 and DECK_SIZE == 1000


# ---------------------------------------------------------------- drawing


def test_a_draw_is_a_thousand_different_ids_from_the_pool():
    pool = filled(5000)
    deck = pool.draw()
    assert len(deck) == 1000 == len(set(deck)) and set(deck) <= set(pool.ids)


def test_draws_differ_from_each_other_but_may_overlap():
    pool = filled(5000, rng=random.Random(3))
    first, second = pool.draw(), pool.draw()
    assert set(first) != set(second)
    assert set(first) & set(second)  # a thousand of five thousand always share some
    # not just the most popular: the top 1,000 are not all that is ever drawn
    assert max(first) > 1000 and max(second) > 1000


def test_a_draw_uses_the_rng_it_is_given():
    pool = filled(5000)
    assert pool.draw(rng=random.Random(5)) == pool.draw(rng=random.Random(5))


def test_a_small_pool_is_drawn_whole_and_shuffled():
    pool = filled(6, rng=random.Random(1))
    deck = pool.draw()
    assert sorted(deck) == [1, 2, 3, 4, 5, 6]


def test_the_pool_is_ready_only_when_finished_and_big_enough():
    pool = filled(DECK_SIZE)
    assert pool.ready
    pool.complete = False
    assert not pool.ready  # unfinished: only the top of the list so far, so not random enough
    assert not filled(DECK_SIZE - 1).ready
    assert not CharacterPool().ready


# ---------------------------------------------------------------- disk


def test_save_then_load_round_trips(tmp_path):
    path = tmp_path / "characters.json"
    pool = filled(10, path=path)
    pool.built_at, pool.next_page = 123.0, 4
    assert pool.save()
    again = CharacterPool(path)
    assert again.load()
    assert again.ids == pool.ids and again.complete and again.built_at == 123.0
    assert again.next_page == 4
    assert not (tmp_path / "characters.json.tmp").exists()


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        '{"version": 99, "ids": [], "built_at": 0, "complete": true, "next_page": 1}',
        '{"version": 1, "ids": ["x"], "built_at": 0, "complete": true, "next_page": 1}',
        '{"version": 1, "built_at": 0, "complete": true, "next_page": 1}',
        "[]",
    ],
)
def test_an_unreadable_file_is_ignored_with_a_warning(tmp_path, caplog, text):
    path = tmp_path / "characters.json"
    path.write_text(text, encoding="utf-8")
    pool = CharacterPool(path)
    with caplog.at_level(logging.WARNING):
        assert pool.load() is False
    assert "Ignoring the saved character list" in caplog.text
    assert len(pool) == 0 and not pool.complete


def test_loading_without_a_file_or_a_path_is_quietly_false(tmp_path):
    assert CharacterPool(tmp_path / "none.json").load() is False
    assert CharacterPool().load() is False
    assert CharacterPool().save() is False


def test_loading_drops_duplicate_ids_but_keeps_the_order(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(
        json.dumps({"version": 1, "ids": [3, 1, 3, 2], "built_at": 1, "complete": True,
                    "next_page": 1}),
        encoding="utf-8",
    )  # fmt: skip
    pool = CharacterPool(path)
    pool.load()
    assert pool.ids == [3, 1, 2]


def test_a_save_that_cannot_write_says_so_and_does_not_crash(tmp_path, caplog):
    blocker = tmp_path / "blocked"
    blocker.write_text("a file, not a folder", encoding="utf-8")
    pool = filled(3, path=blocker / "characters.json")
    with caplog.at_level(logging.WARNING):
        assert pool.save() is False
    assert "Could not save the character list" in caplog.text


def test_needs_build_when_empty_unfinished_or_a_week_old():
    clock = FakeClock(1000.0)
    assert CharacterPool(clock=clock).needs_build()
    pool = filled(5, clock=clock)
    pool.built_at = 1000.0
    assert not pool.needs_build()
    pool.complete = False
    assert pool.needs_build()
    pool.complete = True
    clock.advance(pool_module.REFRESH_AFTER - 1)
    assert not pool.needs_build()
    clock.advance(1)
    assert pool.needs_build()


# ---------------------------------------------------------------- building


async def test_build_downloads_every_page_slowly_and_saves(tmp_path):
    client, sleeper = FakeAniList(pages_of(3)), Sleeper()
    pool = CharacterPool(tmp_path / "c.json", clock=FakeClock(500.0))
    assert await pool.build(client, sleep=sleeper, pause=6.0) is True
    assert client.requested == [1, 2, 3]
    assert sleeper.calls == [6.0, 6.0]  # paused between pages, not after the last
    assert len(pool) == 9 and pool.complete and pool.built_at == 500.0
    saved = json.loads((tmp_path / "c.json").read_text("utf-8"))
    assert saved["complete"] is True and len(saved["ids"]) == 9


async def test_the_default_pause_is_six_seconds():
    sleeper = Sleeper()
    await CharacterPool().build(FakeAniList(pages_of(2)), sleep=sleeper)
    assert sleeper.calls == [6.0]


async def test_build_keeps_favourites_order_and_drops_duplicates():
    pool = CharacterPool()
    await pool.build(FakeAniList([[{"id": 1}, {"id": 2}], [{"id": 2}, {"id": 3}]]), sleep=Sleeper())
    assert pool.ids == [1, 2, 3]


async def test_build_stops_at_the_page_limit(monkeypatch):
    monkeypatch.setattr(pool_module, "MAX_PAGES", 4)
    client = FakeAniList(pages_of(50))
    pool = CharacterPool()
    assert await pool.build(client, sleep=Sleeper()) is True
    assert client.requested == [1, 2, 3, 4] and pool.complete


async def test_the_list_is_saved_every_few_pages_while_building(tmp_path, monkeypatch):
    monkeypatch.setattr(pool_module, "SAVE_EVERY", 2)
    seen = []
    path = tmp_path / "c.json"

    class Watching(FakeAniList):
        async def character_page(self, page):
            seen.append(json.loads(path.read_text("utf-8"))["ids"] if path.exists() else None)
            return await super().character_page(page)

    await CharacterPool(path).build(Watching(pages_of(5)), sleep=Sleeper())
    assert [None if s is None else len(s) for s in seen] == [None, None, 6, 6, 12]


async def test_a_rate_limit_waits_then_carries_on_with_the_same_page():
    client = FakeAniList(pages_of(2), outcomes=[AniListRateLimited(42)])
    sleeper = Sleeper()
    pool = CharacterPool()
    assert await pool.build(client, sleep=sleeper) is True
    assert client.requested == [1, 1, 2] and sleeper.calls[0] == 42


async def test_endless_rate_limiting_gives_up_and_keeps_what_it_has(tmp_path, caplog):
    client = FakeAniList(pages_of(3), outcomes=[None] + [AniListRateLimited(1)] * 20)
    pool = CharacterPool(tmp_path / "c.json")
    with caplog.at_level(logging.WARNING):
        assert await pool.build(client, sleep=Sleeper()) is False
    assert "rate limiting" in caplog.text
    assert len(pool) == 3 and not pool.complete and pool.next_page == 2


async def test_unavailable_is_retried_a_few_times_then_the_build_pauses(tmp_path, caplog):
    client = FakeAniList(pages_of(3), outcomes=[None] + [AniListUnavailable("down")] * 5)
    sleeper = Sleeper()
    pool = CharacterPool(tmp_path / "c.json")
    with caplog.at_level(logging.WARNING):
        assert await pool.build(client, sleep=sleeper) is False
    assert "Character list build stopped: down" in caplog.text
    assert len(pool) == 3 and not pool.complete and pool.next_page == 2
    assert pool_module.UNAVAILABLE_WAIT in sleeper.calls


async def test_one_unavailable_blip_is_survived():
    pool = CharacterPool()
    assert await pool.build(FakeAniList(pages_of(2), [AniListUnavailable("blip")]), sleep=Sleeper())
    assert len(pool) == 6


async def test_an_error_on_the_very_first_page_is_reported_not_hidden(caplog):
    client = FakeAniList(pages_of(2), outcomes=[AniListError("Cannot query field")])
    pool = CharacterPool()
    with caplog.at_level(logging.WARNING):
        assert await pool.build(client, sleep=Sleeper()) is False
    assert "stopped on page 1: Cannot query field" in caplog.text and len(pool) == 0


async def test_anilist_refusing_a_deep_page_counts_as_the_end_of_the_list():
    class Capped(FakeAniList):
        async def character_page(self, page):
            if page > 25:
                raise AniListError("page limit reached")
            return await super().character_page(page)

    pool = CharacterPool()
    assert await pool.build(Capped(pages_of(40, size=2)), sleep=Sleeper()) is True
    assert pool.complete and len(pool) == 50


async def test_an_unfinished_build_resumes_where_it_stopped(tmp_path):
    clock = FakeClock(1000.0)
    path = tmp_path / "c.json"
    first = CharacterPool(path, clock=clock)
    await first.build(
        FakeAniList(pages_of(5), outcomes=[None, None] + [AniListUnavailable("x")] * 5),
        sleep=Sleeper(),
    )
    assert not first.complete and first.next_page == 3

    clock.advance(600)  # restarted ten minutes later
    second = CharacterPool(path, clock=clock)
    assert second.load() and not second.complete
    client = FakeAniList(pages_of(5))
    assert await second.build(client, sleep=Sleeper()) is True
    assert client.requested == [3, 4, 5]  # did not start over
    assert len(second) == 15 and second.built_at == 1000.0


async def test_an_old_unfinished_build_starts_over(tmp_path):
    clock = FakeClock(1000.0)
    path = tmp_path / "c.json"
    first = CharacterPool(path, clock=clock)
    await first.build(
        FakeAniList(pages_of(4), outcomes=[None] + [AniListUnavailable("x")] * 5), sleep=Sleeper()
    )
    clock.advance(RESUME_WINDOW + 1)
    second = CharacterPool(path, clock=clock)
    second.load()
    client = FakeAniList(pages_of(4))
    await second.build(client, sleep=Sleeper())
    assert client.requested == [1, 2, 3, 4]


async def test_a_refresh_keeps_serving_the_old_list_and_never_saves_a_partial_one(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(pool_module, "SAVE_EVERY", 1)  # a first build would save after every page
    clock = FakeClock(1000.0)
    path = tmp_path / "c.json"
    old = CharacterPool(path, clock=clock)
    await old.build(FakeAniList([[{"id": 1}]]), sleep=Sleeper())
    on_disk = path.read_text("utf-8")

    clock.advance(pool_module.REFRESH_AFTER + 10)
    during = []

    class Spy(FakeAniList):
        async def character_page(self, page):
            during.append((list(old.ids), path.read_text("utf-8") == on_disk))
            return await super().character_page(page)

    assert await old.build(Spy(pages_of(3)), sleep=Sleeper()) is True
    assert all(ids == [1] and unchanged for ids, unchanged in during)
    assert len(old) == 9  # swapped in at the end
    assert json.loads(path.read_text("utf-8"))["complete"] is True


async def test_a_failed_refresh_leaves_the_old_complete_list_alone(tmp_path):
    clock = FakeClock(1000.0)
    old = CharacterPool(tmp_path / "c.json", clock=clock)
    await old.build(FakeAniList([[{"id": 1}]]), sleep=Sleeper())
    clock.advance(pool_module.REFRESH_AFTER + 10)
    failing = FakeAniList(pages_of(3), outcomes=[None] + [AniListUnavailable("x")] * 5)
    assert await old.build(failing, sleep=Sleeper()) is False
    assert old.complete and old.ids == [1]
    assert json.loads((tmp_path / "c.json").read_text("utf-8"))["ids"] == [1]


async def test_a_build_that_finds_nobody_is_not_published(tmp_path):
    pool = CharacterPool(tmp_path / "c.json")
    assert await pool.build(FakeAniList([[]]), sleep=Sleeper()) is False
    assert not pool.complete and not (tmp_path / "c.json").exists()


async def test_only_one_build_runs_at_a_time():
    gate = asyncio.Event()

    class Slow(FakeAniList):
        async def character_page(self, page):
            await gate.wait()
            return await super().character_page(page)

    pool = CharacterPool()
    first = asyncio.create_task(pool.build(Slow(pages_of(1)), sleep=Sleeper()))
    await asyncio.sleep(0)
    assert await pool.build(FakeAniList(pages_of(1)), sleep=Sleeper()) is False
    gate.set()
    assert await first is True


async def test_maintain_builds_then_checks_again_later_and_retries_sooner_after_a_failure():
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 4:
            raise asyncio.CancelledError

    pool = CharacterPool(clock=FakeClock(1000.0))
    client = FakeAniList(pages_of(1), outcomes=[AniListUnavailable("x")] * 3)
    with pytest.raises(asyncio.CancelledError):
        await pool.maintain(client, sleep=sleep)
    assert sleeps[:3] == [30.0, 30.0, pool_module.RETRY_AFTER_FAILURE]
    assert pool.complete
    assert sleeps[3] == pool_module.RECHECK_EVERY


# ---------------------------------------------------------------- names (for /guess-character)


def named_pages(count, size=3):
    return [
        [{"id": p * 100 + i, "name": {"full": f"Name {p * 100 + i}"}} for i in range(size)]
        for p in range(1, count + 1)
    ]


async def test_build_keeps_each_characters_name(tmp_path):
    pool = CharacterPool(tmp_path / "c.json")
    await pool.build(FakeAniList(named_pages(2)), sleep=Sleeper())
    assert pool.names == {100: "Name 100", 101: "Name 101", 102: "Name 102",
                          200: "Name 200", 201: "Name 201", 202: "Name 202"}  # fmt: skip
    saved = json.loads((tmp_path / "c.json").read_text("utf-8"))
    assert saved["version"] == 2 and saved["names"][0] == "Name 100"
    assert len(saved["names"]) == len(saved["ids"])


async def test_a_character_without_a_name_is_kept_without_one():
    pool = CharacterPool()
    await pool.build(
        FakeAniList([[{"id": 1}, {"id": 2, "name": {"full": "Two"}}]]), sleep=Sleeper()
    )
    assert pool.ids == [1, 2] and pool.names == {2: "Two"}


def test_save_then_load_round_trips_the_names(tmp_path):
    path = tmp_path / "c.json"
    pool = filled(4, path=path)
    pool.names.pop(3)  # one without a name
    pool.save()
    again = CharacterPool(path)
    assert again.load() and again.names == {1: "Name 1", 2: "Name 2", 4: "Name 4"}


def test_a_version_1_file_still_loads_but_asks_for_a_rebuild(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(
        json.dumps({"version": 1, "ids": list(range(1, 1501)), "built_at": 1000.0,
                    "complete": True, "next_page": 1}),
        encoding="utf-8",
    )  # fmt: skip
    pool = CharacterPool(path, clock=FakeClock(1000.0))
    assert pool.load() and pool.ready and pool.names == {}
    assert not pool.guessable  # no wrong answers to offer yet
    assert pool.needs_build()  # one rebuild adds the names, while the old ids keep being served


def test_a_file_whose_names_do_not_match_its_ids_is_ignored(tmp_path, caplog):
    path = tmp_path / "c.json"
    path.write_text(
        json.dumps({"version": 2, "ids": [1, 2, 3], "names": ["A"], "built_at": 1,
                    "complete": True, "next_page": 1}),
        encoding="utf-8",
    )  # fmt: skip
    with caplog.at_level(logging.WARNING):
        assert CharacterPool(path).load() is False
    assert "names and ids do not match" in caplog.text


def test_a_named_list_does_not_ask_for_a_rebuild():
    clock = FakeClock(1000.0)
    pool = filled(5, clock=clock)
    pool.built_at = 1000.0
    assert not pool.needs_build()


async def test_the_rebuild_after_a_version_1_file_adds_names_and_keeps_serving_ids(tmp_path):
    path = tmp_path / "c.json"
    clock = FakeClock(1000.0)
    path.write_text(
        json.dumps({"version": 1, "ids": [100, 101], "built_at": 1000.0, "complete": True,
                    "next_page": 1}),
        encoding="utf-8",
    )  # fmt: skip
    pool = CharacterPool(path, clock=clock)
    pool.load()
    seen = []

    class Spy(FakeAniList):
        async def character_page(self, page):
            seen.append((list(pool.ids), dict(pool.names)))
            return await super().character_page(page)

    await pool.build(Spy(named_pages(1)), sleep=Sleeper())
    assert seen == [([100, 101], {})]  # the old ids were served during the rebuild
    assert pool.names[100] == "Name 100" and not pool.needs_build()


async def test_a_resumed_build_keeps_the_names_it_already_had(tmp_path):
    clock = FakeClock(1000.0)
    path = tmp_path / "c.json"
    first = CharacterPool(path, clock=clock)
    await first.build(
        FakeAniList(named_pages(4), outcomes=[None, None] + [AniListUnavailable("x")] * 5),
        sleep=Sleeper(),
    )
    second = CharacterPool(path, clock=clock)
    second.load()
    await second.build(FakeAniList(named_pages(4)), sleep=Sleeper())
    assert len(second.names) == 12 and second.names[100] == "Name 100"


def test_the_guessable_pool_needs_names_as_well_as_a_finished_list():
    pool = filled(DECK_SIZE)
    assert pool.guessable
    pool.names = {i: f"N{i}" for i in range(1, pool_module.MIN_GUESS_NAMES)}
    assert not pool.guessable
    pool.names[999] = "enough"
    assert pool.guessable
    pool.complete = False
    assert not pool.guessable


def test_wrong_answers_are_other_characters_with_different_names():
    pool = filled(30, rng=random.Random(2))
    pool.names[5] = "Same Name"
    pool.names[6] = "same name"  # a namesake of the answer must not be offered
    pool.names[7] = "Twin"
    pool.names[8] = "TWIN"
    for _ in range(20):
        others = pool.pick_others(5, 3)
        ids = [i for i, _ in others]
        labels = [n.casefold() for _, n in others]
        assert len(others) == 3 and 5 not in ids and 6 not in ids
        assert len(set(ids)) == 3 and len(set(labels)) == 3
        assert all(pool.names[i] == n for i, n in others)


def test_wrong_answers_use_the_given_random_source_and_stop_when_names_run_out():
    pool = filled(30)
    assert pool.pick_others(1, 3, random.Random(4)) == pool.pick_others(1, 3, random.Random(4))
    tiny = CharacterPool()
    tiny.names = {1: "A", 2: "B"}
    assert len(tiny.pick_others(1, 3)) == 1
    assert CharacterPool().pick_others(1, 3) == []


def test_namesakes_of_each_other_are_offered_only_once_whatever_their_case():
    pool = CharacterPool()
    pool.names = {1: "Answer", 2: "answer", 3: "Twin", 4: "TWIN", 5: "Other"}
    for seed in range(10):
        others = pool.pick_others(1, 3, random.Random(seed))
        labels = [n.casefold() for _, n in others]
        assert sorted(labels) == ["other", "twin"]
        assert len(set(labels)) == len(labels) == 2


def test_the_answer_is_never_its_own_wrong_answer_even_without_a_saved_name():
    pool = CharacterPool()
    pool.names = {2: "B", 3: "C", 4: "D"}  # the answer, 1, has no name saved
    for seed in range(10):
        assert 1 not in [i for i, _ in pool.pick_others(1, 3, random.Random(seed))]
    pool.names[1] = "A"
    pool.names[2] = "A"  # and a namesake of the answer is left out
    ids = {i for i, _ in pool.pick_others(1, 3, random.Random(1))}
    assert ids == {3, 4}

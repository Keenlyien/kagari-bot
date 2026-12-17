import asyncio
import json
import logging
import random

import pytest

from kagari import catalog as catalog_module
from kagari.anilist import AniListError, AniListRateLimited, AniListUnavailable
from kagari.catalog import MAX_PAGES, RESUME_WINDOW, Catalog, Entry, normalize
from tests.conftest import FakeClock


def media(id, romaji, english=None, *, synonyms=(), year=2020, fmt="TV", genres=("Action",),
          score=80, episodes=12):  # fmt: skip
    return {
        "id": id,
        "title": {"romaji": romaji, "english": english},
        "synonyms": list(synonyms),
        "seasonYear": year,
        "format": fmt,
        "genres": list(genres),
        "averageScore": score,
        "episodes": episodes,
    }


def entry(id, romaji, english=None, **kw):
    return Entry.from_media(media(id, romaji, english, **kw))


def catalog_of(*entries, **kw):
    catalog = Catalog(**kw)
    catalog._set_entries(entries)
    catalog.complete = True
    return catalog


SAMPLE = [
    entry(1, "Sousou no Frieren", "Frieren: Beyond Journey's End", synonyms=["Frieren"]),
    entry(2, "Shingeki no Kyojin", "Attack on Titan"),
    entry(3, "Steins;Gate"),
    entry(4, "Fire Force"),
    entry(5, "Friday Night Lights"),
    entry(6, "Re:Zero kara Hajimeru Isekai Seikatsu", "Re:ZERO -Starting Life in Another World-"),
    entry(7, "Boku no Hero Academia", "My Hero Academia"),
    entry(8, "Pokémon"),
    entry(9, "Frieren Special"),
]


def names(entries):
    return [e.english or e.romaji for e in entries]


# ---------------------------------------------------------------- normalize


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Steins;Gate", "steins gate"),
        ("  Fate/stay   night ", "fate stay night"),
        ("Pokémon", "pokemon"),
        ("Re:ZERO -Starting Life-", "re zero starting life"),
        ("葬送のフリーレン", "葬送のフリーレン"),
        ("", ""),
        ("!!!", ""),
    ],
)
def test_normalize(raw, expected):
    assert normalize(raw) == expected


# ---------------------------------------------------------------- entries


def test_entry_from_media_cleans_up_what_anilist_sends():
    e = Entry.from_media(
        {"id": 5, "title": {"romaji": " X ", "english": None}, "synonyms": ["a", None, ""],
         "genres": ["Drama", None], "averageScore": None, "episodes": True, "seasonYear": 2001}
    )  # fmt: skip
    assert (e.romaji, e.english, e.synonyms, e.genres) == ("X", None, ("a",), ("Drama",))
    assert (e.score, e.episodes, e.year) == (None, None, 2001)  # True is not an episode count


@pytest.mark.parametrize(
    "bad",
    [None, "x", {}, {"id": "1", "title": {"romaji": "A"}}, {"id": 1}, {"id": 1, "title": {}},
     {"id": 1, "title": {"romaji": "  ", "english": None}}, {"id": True, "title": {"romaji": "A"}}],
)  # fmt: skip
def test_entry_from_media_rejects_unusable_data(bad):
    assert Entry.from_media(bad) is None


def test_entry_survives_a_json_round_trip():
    original = entry(7, "Boku no Hero Academia", "My Hero Academia", synonyms=["BNHA"])
    assert Entry.from_json(json.loads(json.dumps(original.to_json()))) == original


def test_as_media_matches_the_shape_the_autocomplete_code_reads():
    assert entry(3, "Steins;Gate", year=2011).as_media() == {
        "id": 3,
        "title": {"romaji": "Steins;Gate", "english": None},
        "seasonYear": 2011,
        "format": "TV",
    }


# ---------------------------------------------------------------- searching


@pytest.mark.parametrize("typed", ["fri", "friere", "frieren", "FRIEREN", " frieren "])
def test_half_typed_words_find_the_title(typed):
    # The bug this exists for: AniList finds "frieren" but not "friere" or "fri".
    assert names(catalog_of(*SAMPLE).search(typed))[0] == "Frieren: Beyond Journey's End"


def test_titles_starting_with_the_text_rank_before_words_inside_a_title():
    found = names(catalog_of(*SAMPLE).search("fri"))
    assert found[0] == "Frieren: Beyond Journey's End"  # starts with it (and is more popular)
    assert set(found) == {"Frieren: Beyond Journey's End", "Friday Night Lights", "Frieren Special"}
    assert found.index("Friday Night Lights") < found.index("Frieren Special")  # popularity order


def test_a_word_inside_a_title_matches():
    assert names(catalog_of(*SAMPLE).search("titan")) == ["Attack on Titan"]
    assert names(catalog_of(*SAMPLE).search("hero acad")) == ["My Hero Academia"]


def test_every_word_must_start_a_word_but_order_does_not_matter():
    assert names(catalog_of(*SAMPLE).search("titan attack")) == ["Attack on Titan"]


def test_other_language_titles_and_synonyms_match():
    assert names(catalog_of(*SAMPLE).search("shingeki"))[0] == "Attack on Titan"
    assert names(catalog_of(*SAMPLE).search("kyojin")) == ["Attack on Titan"]


def test_punctuation_and_accents_do_not_get_in_the_way():
    c = catalog_of(*SAMPLE)
    assert names(c.search("steinsgate")) == ["Steins;Gate"]
    assert names(c.search("steins gate")) == ["Steins;Gate"]
    assert names(c.search("pokemon")) == ["Pokémon"]
    assert names(c.search("re zero"))[0].startswith("Re:ZERO")


@pytest.mark.parametrize(
    ("typo", "title"),
    [
        ("freiren", "Frieren: Beyond Journey's End"),
        ("atack on titan", "Attack on Titan"),
        ("fier force", "Fire Force"),
    ],
)
def test_typos_still_find_the_title(typo, title):
    assert title in names(catalog_of(*SAMPLE).search(typo))


@pytest.mark.parametrize("junk", ["xqzv", "zzzzzz", "qqq www"])
def test_nonsense_finds_nothing(junk):
    assert catalog_of(*SAMPLE).search(junk) == []


def test_short_input_and_an_empty_catalog_find_nothing():
    assert catalog_of(*SAMPLE).search("f") == []
    assert catalog_of(*SAMPLE).search("   ") == []
    assert Catalog().search("frieren") == []


def test_search_respects_the_limit():
    many = [entry(i, f"Story Number {i}") for i in range(1, 40)]
    assert len(catalog_of(*many).search("story")) == 10
    assert len(catalog_of(*many).search("story", limit=3)) == 3


def test_the_typo_search_is_not_used_when_there_are_real_matches():
    # "fire" matches Fire Force exactly; it must not also drag in loose look-alikes.
    assert names(catalog_of(*SAMPLE).search("fire")) == ["Fire Force"]


# ---------------------------------------------------------------- saving and loading


def test_save_and_load_round_trip(tmp_path):
    path = tmp_path / "data" / "catalog.json"  # the folder does not exist yet
    saved = catalog_of(*SAMPLE, clock=FakeClock(5000.0))
    saved.path, saved.built_at, saved.next_page = path, 4000.0, 1
    assert saved.save()

    loaded = Catalog(path)
    assert loaded.load()
    assert loaded.size == len(SAMPLE) and loaded.complete and loaded.built_at == 4000.0
    assert names(loaded.search("friere"))[0] == "Frieren: Beyond Journey's End"
    assert not list(path.parent.glob("*.tmp"))  # no leftovers from the atomic write


@pytest.mark.parametrize(
    "content",
    ["", "not json", "[]", '{"version": 99}', '{"version": 1}',
     json.dumps({"version": 1, "built_at": 1, "complete": True, "next_page": 1,
                 "entries": [{"i": 1}]})],
)  # fmt: skip
def test_a_damaged_file_is_ignored_with_a_warning_not_a_crash(tmp_path, caplog, content):
    path = tmp_path / "catalog.json"
    path.write_text(content, encoding="utf-8")
    catalog = Catalog(path)
    with caplog.at_level(logging.WARNING):
        assert catalog.load() is False
    assert catalog.size == 0 and "Ignoring the saved title list" in caplog.text


def test_loading_without_a_file_or_a_path_is_quietly_false(tmp_path):
    assert Catalog(tmp_path / "missing.json").load() is False
    assert Catalog().load() is False
    assert Catalog().save() is False


def test_an_unwritable_location_is_reported_but_does_not_raise(tmp_path, caplog):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, so a folder cannot be created under it")
    catalog = Catalog(blocker / "sub" / "catalog.json")
    with caplog.at_level(logging.WARNING):
        assert catalog.save() is False
    assert "Could not save the title list" in caplog.text


def test_needs_build_when_empty_unfinished_or_a_week_old(tmp_path):
    clock = FakeClock(10_000_000.0)
    assert Catalog(clock=clock).needs_build()  # empty

    fresh = catalog_of(*SAMPLE, clock=clock)
    fresh.built_at = clock()
    assert not fresh.needs_build()

    clock.advance(catalog_module.REFRESH_AFTER + 1)
    assert fresh.needs_build()  # stale

    fresh.built_at, fresh.complete = clock(), False
    assert fresh.needs_build()  # unfinished


# ---------------------------------------------------------------- building


class FakeAniList:
    """Serves catalog pages; `outcomes` are errors (or None for success) used up one per call."""

    def __init__(self, pages=None, outcomes=None):
        self.pages = pages or []
        self.outcomes = list(outcomes or [])  # exceptions (or None) consumed before real pages
        self.requested = []

    async def catalog_page(self, page):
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
    return [
        [media(p * 100 + i, f"Title {p}-{i}") for i in range(size)] for p in range(1, count + 1)
    ]


async def test_build_downloads_every_page_slowly_and_saves(tmp_path):
    client, sleeper = FakeAniList(pages_of(3)), Sleeper()
    catalog = Catalog(tmp_path / "c.json", clock=FakeClock(500.0))
    assert await catalog.build(client, sleep=sleeper, pause=6.0) is True

    assert client.requested == [1, 2, 3]
    assert sleeper.calls == [6.0, 6.0]  # paused between pages, not after the last
    assert catalog.size == 9 and catalog.complete and catalog.built_at == 500.0
    saved = json.loads((tmp_path / "c.json").read_text("utf-8"))
    assert saved["complete"] is True and len(saved["entries"]) == 9


async def test_build_keeps_popularity_order_and_drops_duplicates():
    page1 = [media(1, "A"), media(2, "B")]
    page2 = [media(2, "B again"), media(3, "C"), {"junk": True}, None]  # shifted while paging
    catalog = Catalog()
    await catalog.build(FakeAniList([page1, page2]), sleep=Sleeper())
    assert [e.id for e in catalog._entries] == [1, 2, 3]
    assert catalog._entries[1].romaji == "B"  # the first copy wins


async def test_build_stops_at_the_page_limit(monkeypatch):
    monkeypatch.setattr(catalog_module, "MAX_PAGES", 4)
    client = FakeAniList(pages_of(50))
    catalog = Catalog()
    assert await catalog.build(client, sleep=Sleeper()) is True
    assert client.requested == [1, 2, 3, 4] and catalog.complete


def test_the_page_limit_is_about_five_thousand_titles():
    assert MAX_PAGES * 50 == 5000


async def test_search_works_while_the_first_build_is_still_running(tmp_path):
    seen = []

    class Watching(FakeAniList):
        async def catalog_page(self, page):
            seen.append(len(catalog))  # entries available to searches at each request
            return await super().catalog_page(page)

    catalog = Catalog(tmp_path / "c.json")
    monkey = catalog_module.SAVE_EVERY
    catalog_module.SAVE_EVERY = 2
    try:
        await catalog.build(Watching(pages_of(5)), sleep=Sleeper())
    finally:
        catalog_module.SAVE_EVERY = monkey
    assert seen == [0, 0, 6, 6, 12]  # grows every 2 pages, so suggestions improve as it goes


async def test_a_rate_limit_waits_then_carries_on_with_the_same_page():
    client = FakeAniList(pages_of(2), outcomes=[AniListRateLimited(42)])
    sleeper = Sleeper()
    catalog = Catalog()
    assert await catalog.build(client, sleep=sleeper) is True
    assert client.requested == [1, 1, 2]
    assert sleeper.calls[0] == 42


async def test_endless_rate_limiting_gives_up_and_keeps_what_it_has(tmp_path, caplog):
    # Page 1 works; page 2 is rate limited every time.
    client = FakeAniList(pages_of(3), outcomes=[None] + [AniListRateLimited(1)] * 20)
    catalog = Catalog(tmp_path / "c.json")
    with caplog.at_level(logging.WARNING):
        assert await catalog.build(client, sleep=Sleeper()) is False
    assert "rate limiting" in caplog.text
    assert catalog.size == 3 and not catalog.complete and catalog.next_page == 2


async def test_unavailable_is_retried_a_few_times_then_the_build_pauses(tmp_path, caplog):
    client = FakeAniList(pages_of(3), outcomes=[None] + [AniListUnavailable("down")] * 5)
    sleeper = Sleeper()
    catalog = Catalog(tmp_path / "c.json")
    with caplog.at_level(logging.WARNING):
        assert await catalog.build(client, sleep=sleeper) is False
    assert "Title list build stopped: down" in caplog.text
    assert catalog.size == 3 and not catalog.complete and catalog.next_page == 2
    assert catalog_module.UNAVAILABLE_WAIT in sleeper.calls


async def test_one_unavailable_blip_is_survived():
    client = FakeAniList(pages_of(2), outcomes=[AniListUnavailable("blip")])
    catalog = Catalog()
    assert await catalog.build(client, sleep=Sleeper()) is True
    assert catalog.size == 6


async def test_an_error_on_the_very_first_page_is_reported_not_hidden(caplog):
    client = FakeAniList(pages_of(2), outcomes=[AniListError("Cannot query field")])
    catalog = Catalog()
    with caplog.at_level(logging.WARNING):
        assert await catalog.build(client, sleep=Sleeper()) is False
    assert "stopped on page 1: Cannot query field" in caplog.text
    assert catalog.size == 0


async def test_anilist_refusing_a_deep_page_counts_as_the_end_of_the_list():
    class Capped(FakeAniList):
        async def catalog_page(self, page):
            if page > 25:
                raise AniListError("page limit reached")
            return await super().catalog_page(page)

    catalog = Catalog()
    assert await catalog.build(Capped(pages_of(40, size=2)), sleep=Sleeper()) is True
    assert catalog.complete and catalog.size == 50


async def test_an_unfinished_build_resumes_where_it_stopped(tmp_path):
    clock = FakeClock(1000.0)
    path = tmp_path / "c.json"
    first = Catalog(path, clock=clock)
    await first.build(
        FakeAniList(pages_of(5), outcomes=[None, None] + [AniListUnavailable("x")] * 5),
        sleep=Sleeper(),
    )
    assert not first.complete and first.next_page == 3

    clock.advance(600)  # restarted ten minutes later
    second = Catalog(path, clock=clock)
    assert second.load() and not second.complete
    client = FakeAniList(pages_of(5))
    assert await second.build(client, sleep=Sleeper()) is True
    assert client.requested == [3, 4, 5]  # did not start over
    assert second.size == 15 and second.built_at == 1000.0


async def test_an_old_unfinished_build_starts_over(tmp_path):
    clock = FakeClock(1000.0)
    path = tmp_path / "c.json"
    first = Catalog(path, clock=clock)
    await first.build(FakeAniList(pages_of(4), outcomes=[None] + [AniListUnavailable("x")] * 5),
                      sleep=Sleeper())  # fmt: skip
    clock.advance(RESUME_WINDOW + 1)
    second = Catalog(path, clock=clock)
    second.load()
    client = FakeAniList(pages_of(4))
    await second.build(client, sleep=Sleeper())
    assert client.requested == [1, 2, 3, 4]


async def test_a_refresh_keeps_serving_the_old_list_and_never_saves_a_partial_one(tmp_path):
    clock = FakeClock(1000.0)
    path = tmp_path / "c.json"
    old = Catalog(path, clock=clock)
    await old.build(FakeAniList([[media(1, "Old Show")]]), sleep=Sleeper())
    on_disk = path.read_text("utf-8")

    clock.advance(catalog_module.REFRESH_AFTER + 10)
    during = []

    class Spy(FakeAniList):
        async def catalog_page(self, page):
            during.append((names(old.search("show")), path.read_text("utf-8") == on_disk))
            return await super().catalog_page(page)

    assert await old.build(Spy(pages_of(3)), sleep=Sleeper()) is True
    assert all(found == ["Old Show"] and unchanged for found, unchanged in during)
    assert old.size == 9 and old.search("show") == []  # swapped in at the end
    assert json.loads(path.read_text("utf-8"))["complete"] is True


async def test_a_failed_refresh_leaves_the_old_complete_list_alone(tmp_path):
    clock = FakeClock(1000.0)
    old = Catalog(tmp_path / "c.json", clock=clock)
    await old.build(FakeAniList([[media(1, "Old Show")]]), sleep=Sleeper())
    clock.advance(catalog_module.REFRESH_AFTER + 10)
    failing = FakeAniList(pages_of(3), outcomes=[None] + [AniListUnavailable("x")] * 5)
    assert await old.build(failing, sleep=Sleeper()) is False
    assert old.complete and names(old.search("show")) == ["Old Show"]
    assert json.loads((tmp_path / "c.json").read_text("utf-8"))["entries"][0]["r"] == "Old Show"


async def test_only_one_build_runs_at_a_time():
    gate = asyncio.Event()

    class Slow(FakeAniList):
        async def catalog_page(self, page):
            await gate.wait()
            return await super().catalog_page(page)

    catalog = Catalog()
    first = asyncio.create_task(catalog.build(Slow(pages_of(1)), sleep=Sleeper()))
    await asyncio.sleep(0)
    assert await catalog.build(FakeAniList(pages_of(1)), sleep=Sleeper()) is False
    gate.set()
    assert await first is True


async def test_maintain_builds_then_checks_again_later_and_retries_sooner_after_a_failure():
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 4:
            raise asyncio.CancelledError

    catalog = Catalog(clock=FakeClock(1000.0))
    client = FakeAniList(pages_of(1), outcomes=[AniListUnavailable("x")] * 3)
    with pytest.raises(asyncio.CancelledError):
        await catalog.maintain(client, sleep=sleep)
    # unavailable x3 (two waits of 30 s), failure -> retry in 15 min, then a successful build
    assert sleeps[:3] == [30.0, 30.0, catalog_module.RETRY_AFTER_FAILURE]
    assert catalog.complete
    assert sleeps[3] == catalog_module.RECHECK_EVERY


# ---------------------------------------------------------------- random picks


def pool():
    return [
        entry(1, "Action Show", genres=("Action", "Drama"), score=90, episodes=12),
        entry(2, "Comedy Movie", genres=("Comedy",), score=70, episodes=1, fmt="MOVIE"),
        entry(3, "Long Runner", genres=("Action",), score=85, episodes=500),
        entry(4, "Ecchi One", genres=("Comedy", "Ecchi"), score=80, episodes=12),
        entry(5, "A Special", genres=("Comedy",), score=80, episodes=1, fmt="SPECIAL"),
        entry(6, "Unscored", genres=("Comedy",), score=None, episodes=None),
        entry(7, "Short Action", genres=("Action",), score=60, episodes=3, fmt="ONA"),
    ]


def ids(entries):
    return sorted(e.id for e in entries)


def test_matching_without_filters_skips_specials_only():
    assert ids(catalog_of(*pool()).matching()) == [1, 2, 3, 4, 6, 7]  # Ecchi shows are allowed


def test_each_filter_narrows_the_matches():
    c = catalog_of(*pool())
    assert ids(c.matching(genre="Action")) == [1, 3, 7]
    assert ids(c.matching(min_score=8)) == [1, 3, 4]  # 8 means 80/100 or more; unscored is out
    assert ids(c.matching(min_score=9)) == [1]
    assert ids(c.matching(max_episodes=12)) == [1, 2, 4, 7]  # unknown length is out
    assert ids(c.matching(genre="Action", min_score=6, max_episodes=12)) == [1, 7]
    assert c.matching(genre="Horror") == []


def test_score_boundary_matches_what_the_old_query_meant():
    # "min_score 8" has always meant averageScore >= 80, so exactly 80 qualifies.
    c = catalog_of(entry(1, "Exactly Eighty", score=80), entry(2, "Seventy Nine", score=79))
    assert ids(c.matching(min_score=8)) == [1]


def test_pick_is_uniform_not_weighted_by_popularity():
    entries = [entry(i, f"Show {i}") for i in range(1, 6)]  # position = popularity rank
    c = catalog_of(*entries, rng=random.Random(1234))
    counts = {i: 0 for i in range(1, 6)}
    for _ in range(5000):
        picked, _ = c.pick()
        counts[picked.id] += 1
    assert all(abs(n - 1000) < 150 for n in counts.values()), counts  # ~20% each


def test_pick_reports_how_many_matched_and_skips_what_was_shown():
    c = catalog_of(*pool(), rng=random.Random(0))
    picked, total = c.pick(genre="Action", exclude={1, 3})
    assert (picked.id, total) == (7, 3)  # total counts the shown ones too
    assert c.pick(genre="Action", exclude={1, 3, 7}) == (None, 3)
    assert c.pick(genre="Horror") == (None, 0)


def test_comparable_keeps_shows_with_a_usable_number_in_the_formats_recommend_uses():
    c = catalog_of(
        entry(1, "Scored", score=80, episodes=12, fmt="TV"),
        entry(2, "No score", score=None, episodes=1, fmt="MOVIE"),
        entry(3, "Zero score", score=0, episodes=0, fmt="OVA"),
        entry(4, "Special", score=90, episodes=1, fmt="SPECIAL"),
        entry(5, "Short", score=70, episodes=None, fmt="TV_SHORT"),
        entry(6, "Web", score=60, episodes=6, fmt="ONA"),
    )
    assert ids(c.comparable("score")) == [1, 6]
    assert ids(c.comparable("episodes")) == [1, 2, 6]
    with pytest.raises(ValueError):
        c.comparable("popularity")

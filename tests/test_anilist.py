import asyncio
import itertools

import aiohttp
import pytest
from graphql import Visitor, parse, visit
from graphql.language import EnumValueNode, ListValueNode

from kagari import anilist
from kagari.anilist import (
    AniListError,
    AniListNotFound,
    AniListRateLimited,
    AniListUnavailable,
    RateBudget,
    TTLCache,
    build_discover_query,
)
from tests import anilist_schema as schema
from tests.conftest import FakeClock, FakeResponse, make_client, make_media

TOP_QUERIES = [
    anilist.build_top_query(genre=g, format=f, min_popularity=m)
    for g, f, m in itertools.product([False, True], repeat=3)
]


def ok(data=None):
    return lambda q, v: data if data is not None else {"Media": make_media()}


# ---------------------------------------------------------------- queries


@pytest.mark.parametrize(
    "query",
    [
        anilist.Q_MEDIA_BY_SEARCH,
        anilist.Q_MEDIA_BY_ID,
        anilist.Q_AUTOCOMPLETE,
        anilist.Q_AIRING,
        anilist.Q_SEASON,
        anilist.Q_CHARACTER_SEARCH,
        anilist.Q_CHARACTER_BY_ID,
        anilist.Q_CHARACTER_POPULAR,
        *TOP_QUERIES,
        anilist.Q_STUDIO_SEARCH,
        anilist.Q_STUDIO_POPULAR,
        anilist.Q_STUDIO,
        anilist.Q_RELATIONS,
        anilist.Q_CATALOG,
        anilist.Q_POPULAR,
        *[
            build_discover_query(genre=g, min_score=s, max_episodes=e)
            for g, s, e in itertools.product([False, True], repeat=3)
        ],
    ],
)
def test_every_query_is_valid_graphql(query):
    parse(query)  # raises GraphQLSyntaxError if the text is malformed
    if "...MediaFields" in query:
        assert "fragment MediaFields on Media" in query


def test_discover_query_only_declares_filters_in_use():
    bare = build_discover_query(genre=False, min_score=False, max_episodes=False)
    assert "$genre" not in bare and "$minScore" not in bare and "$maxEpisodes" not in bare
    full = build_discover_query(genre=True, min_score=True, max_episodes=True)
    assert "genre: $genre" in full
    assert "averageScore_greater: $minScore" in full
    assert "episodes_lesser: $maxEpisodes" in full


# ---------------------------------------------------------------- caching and responses


async def test_success_is_cached_and_cache_is_isolated():
    client, session, _ = make_client(ok({"Thing": {"a": [1, 2]}}))
    first = await client.query("query { Thing }", {"x": 1})
    first["Thing"]["a"].append(99)  # a caller mutating its copy must not corrupt the cache
    second = await client.query("query { Thing }", {"x": 1})
    assert second == {"Thing": {"a": [1, 2]}}
    assert len(session.calls) == 1


async def test_cache_expires_and_variables_matter():
    client, session, clock = make_client(ok({"Thing": 1}))
    await client.query("query { Thing }", {"x": 1}, ttl=10)
    await client.query("query { Thing }", {"x": 2}, ttl=10)
    assert len(session.calls) == 2
    clock.advance(11)
    await client.query("query { Thing }", {"x": 1}, ttl=10)
    assert len(session.calls) == 3


async def test_404_is_not_found_and_not_cached():
    body = {"data": {"Media": None}, "errors": [{"message": "Not Found.", "status": 404}]}
    client, session, _ = make_client(lambda q, v: FakeResponse(404, body))
    with pytest.raises(AniListNotFound):
        await client.query("query { Media }")
    with pytest.raises(AniListNotFound):
        await client.query("query { Media }")
    assert len(session.calls) == 2


async def test_429_uses_retry_after_and_blocks_further_requests():
    client, session, clock = make_client(
        lambda q, v: FakeResponse(429, {"data": None}, headers={"Retry-After": "17"})
    )
    with pytest.raises(AniListRateLimited) as caught:
        await client.query("query { A }")
    assert caught.value.retry_after == 17

    with pytest.raises(AniListRateLimited) as blocked:  # no second network call while blocked
        await client.query("query { B }")
    assert 1 <= blocked.value.retry_after <= 17
    assert len(session.calls) == 1

    clock.advance(18)
    session.handler = ok({"B": 1})
    assert await client.query("query { B }") == {"B": 1}


async def test_429_without_header_defaults_to_a_minute():
    client, _, _ = make_client(lambda q, v: FakeResponse(429, {"data": None}))
    with pytest.raises(AniListRateLimited) as caught:
        await client.query("query { A }")
    assert caught.value.retry_after == 60


@pytest.mark.parametrize("status", [401, 403, 500, 502, 503])
async def test_server_side_failures_are_unavailable(status):
    client, _, _ = make_client(lambda q, v: FakeResponse(status, {"errors": [{"message": "x"}]}))
    with pytest.raises(AniListUnavailable):
        await client.query("query { A }")


async def test_graphql_errors_with_status_200():
    client, _, _ = make_client(
        lambda q, v: FakeResponse(200, {"errors": [{"message": "Bad field", "status": 400}]})
    )
    with pytest.raises(AniListError, match="Bad field") as caught:
        await client.query("query { A }")
    assert type(caught.value) is AniListError


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(200, raw="<html>not json</html>"),
        FakeResponse(200, payload=["unexpected"]),
        FakeResponse(200, payload={"data": None}),
        FakeResponse(418, payload={}),
    ],
)
async def test_unreadable_responses_are_unavailable(response):
    client, _, _ = make_client(lambda q, v: response)
    with pytest.raises(AniListUnavailable):
        await client.query("query { A }")


@pytest.mark.parametrize("failure", [asyncio.TimeoutError(), aiohttp.ClientConnectionError("boom")])
async def test_network_failures_are_unavailable(failure):
    client, _, _ = make_client(lambda q, v: failure)
    with pytest.raises(AniListUnavailable):
        await client.query("query { A }")


# ---------------------------------------------------------------- local request budget


async def test_budget_blocks_before_anilist_does_and_recovers():
    client, session, clock = make_client(ok({"x": 1}), max_per_minute=3)
    for i in range(3):
        await client.query(f"query {{ q{i} }}")
    with pytest.raises(AniListRateLimited) as caught:
        await client.query("query { q3 }")
    assert 1 <= caught.value.retry_after <= 60
    assert len(session.calls) == 3
    clock.advance(61)
    await client.query("query { q3 }")
    assert len(session.calls) == 4


async def test_cached_answers_do_not_use_budget():
    client, session, _ = make_client(ok({"x": 1}), max_per_minute=1)
    for _ in range(5):
        await client.query("query { same }")
    assert len(session.calls) == 1


async def test_low_priority_requests_stop_early_but_normal_ones_continue():
    client, _, _ = make_client(ok({"x": 1}), max_per_minute=10)  # 60% of 10 = 6
    for i in range(6):
        await client.query(f"query {{ q{i} }}")
    with pytest.raises(AniListRateLimited):
        await client.query("query { low }", low_priority=True)
    await client.query("query { normal }")  # still allowed


def test_rate_budget_window_slides():
    clock = FakeClock(0)
    budget = RateBudget(2, window=60, clock=clock)
    budget.record()
    clock.advance(10)
    budget.record()
    assert budget.retry_after() == 50
    clock.advance(50)
    assert budget.retry_after() == 0
    assert budget.used() == 1


def test_ttl_cache_evicts_oldest_when_full():
    cache = TTLCache(max_size=2, clock=FakeClock())
    cache.set("a", 1, ttl=100)
    cache.set("b", 2, ttl=100)
    cache.set("c", 3, ttl=100)
    assert cache.get("a") == (False, None)
    assert cache.get("c") == (True, 3)
    assert len(cache) == 2


# ---------------------------------------------------------------- the bot's questions


async def test_get_by_search_and_not_found_cases():
    client, _, _ = make_client(ok({"Media": make_media(7)}))
    assert (await client.get_by_search("frieren"))["id"] == 7

    client, _, _ = make_client(ok({"Media": None}))
    with pytest.raises(AniListNotFound):
        await client.get_by_search("zzz")

    client, _, _ = make_client(ok({"Media": make_media(8, isAdult=True)}))
    with pytest.raises(AniListNotFound):
        await client.get_by_id(8)  # adult titles are hidden even when asked for by id


async def test_discover_converts_filters_for_exclusive_comparisons():
    client, session, _ = make_client(ok({"Page": {"media": [make_media(1), None, make_media(2)]}}))
    result = await client.discover(genre="Comedy", min_score=7, max_episodes=13, page=2)
    assert [m["id"] for m in result] == [1, 2]
    variables = session.calls[0]["variables"]
    assert variables == {"page": 2, "genre": "Comedy", "minScore": 69, "maxEpisodes": 14}


async def test_discover_without_filters_sends_only_the_page():
    client, session, _ = make_client(ok({"Page": {"media": []}}))
    assert await client.discover() == []
    assert session.calls[0]["variables"] == {"page": 1}
    assert "$genre" not in session.calls[0]["query"]


async def test_airing_window_pagination_and_filtering():
    pages = {
        1: {
            "pageInfo": {"hasNextPage": True},
            "airingSchedules": [
                {"airingAt": 100, "episode": 1, "media": make_media(1)},
                {"airingAt": 110, "episode": 2, "media": None},
                {"airingAt": 120, "episode": 3, "media": make_media(3, isAdult=True)},
            ],
        },
        2: {
            "pageInfo": {"hasNextPage": False},
            "airingSchedules": [{"airingAt": 130, "episode": 4, "media": make_media(4)}],
        },
    }
    client, session, _ = make_client(lambda q, v: {"Page": pages[v["page"]]})
    entries, cut = await client.airing(1000, 2000, max_pages=5)
    assert [e["airingAt"] for e in entries] == [100, 130]
    assert cut is False
    assert session.calls[0]["variables"] == {"start": 999, "end": 2000, "page": 1}
    assert len(session.calls) == 2


async def test_airing_reports_when_it_hit_the_page_limit():
    page = {"pageInfo": {"hasNextPage": True}, "airingSchedules": []}
    client, session, _ = make_client(lambda q, v: {"Page": page})
    _, cut = await client.airing(0, 10, max_pages=3)
    assert cut is True
    assert len(session.calls) == 3


async def test_autocomplete_and_popular_return_clean_lists():
    client, _, _ = make_client(ok({"Page": {"media": [{"id": 1}, None]}}))
    assert await client.autocomplete("fri") == [{"id": 1}]
    assert await client.popular_media(3) == [{"id": 1}]


async def test_autocomplete_still_works_with_a_budget_of_one():
    client, _, _ = make_client(ok({"Page": {"media": []}}), max_per_minute=1)
    assert await client.autocomplete("abc") == []


ALL_QUERIES = [
    anilist.Q_MEDIA_BY_SEARCH,
    anilist.Q_MEDIA_BY_ID,
    anilist.Q_AUTOCOMPLETE,
    anilist.Q_AIRING,
    anilist.Q_SEASON,
    anilist.Q_CHARACTER_SEARCH,
    anilist.Q_CHARACTER_BY_ID,
    anilist.Q_CHARACTER_POPULAR,
    *TOP_QUERIES,
    anilist.Q_STAFF_CHARACTERS,
    anilist.Q_MEDIA_BY_IDS,
    anilist.Q_STUDIO_SEARCH,
    anilist.Q_STUDIO_POPULAR,
    anilist.Q_STUDIO,
    anilist.Q_RELATIONS,
    anilist.Q_CATALOG,
    anilist.Q_POPULAR,
    *[
        build_discover_query(genre=g, min_score=s, max_episodes=e)
        for g, s, e in itertools.product([False, True], repeat=3)
    ],
]


class _ArgumentCollector(Visitor):
    def __init__(self):
        super().__init__()
        self.fields = {}  # field name -> argument names used
        self.enum_values = {}  # argument name -> enum values used

    def enter_field(self, node, *_):
        names = {a.name.value for a in node.arguments or ()}
        self.fields.setdefault(node.name.value, set()).update(names)

    def enter_argument(self, node, *_):
        value = node.value
        values = value.values if isinstance(value, ListValueNode) else [value]
        found = {v.value for v in values if isinstance(v, EnumValueNode)}
        self.enum_values.setdefault(node.name.value, set()).update(found)


@pytest.mark.parametrize("query", ALL_QUERIES)
def test_query_arguments_and_enum_values_exist_in_the_anilist_schema(query):
    collector = _ArgumentCollector()
    visit(parse(query), collector)

    character_query = query in (
        anilist.Q_CHARACTER_SEARCH,
        anilist.Q_CHARACTER_BY_ID,
        anilist.Q_CHARACTER_POPULAR,
    )
    # Under a character, `media` is Character.media, which has its own arguments.
    media_args = schema.MEDIA_ARGS | (schema.CHARACTER_MEDIA_ARGS if character_query else set())
    if query == anilist.Q_STUDIO:  # Studio.media has its own arguments too
        media_args = schema.STUDIO_MEDIA_ARGS
    for field in ("Media", "media"):
        assert collector.fields.get(field, set()) <= media_args, field
    staff_query = query == anilist.Q_STAFF_CHARACTERS
    for field in ("Character", "characters"):
        allowed = schema.STAFF_CHARACTERS_ARGS if staff_query else schema.CHARACTER_ARGS
        assert collector.fields.get(field, set()) <= allowed, field
    assert collector.fields.get("Staff", set()) <= schema.STAFF_ARGS
    assert collector.fields.get("Studio", set()) <= schema.STUDIO_ARGS
    assert collector.fields.get("airingSchedules", set()) <= schema.AIRING_SCHEDULE_ARGS
    for field, allowed in schema.OTHER_FIELD_ARGS.items():
        if (
            field == "studios" and query == anilist.Q_STUDIO_SEARCH
        ):  # Page.studios, not Media.studios
            allowed = schema.STUDIO_ARGS
        assert collector.fields.get(field, set()) <= allowed, field
    assert collector.enum_values.get("format_in", set()) <= schema.MEDIA_FORMAT
    assert collector.enum_values.get("type", set()) <= schema.MEDIA_TYPE
    assert collector.enum_values.get("language", set()) <= schema.STAFF_LANGUAGE
    assert (
        collector.enum_values.get("sort", set())
        <= schema.MEDIA_SORT | schema.AIRING_SORT | schema.CHARACTER_SORT | schema.STUDIO_SORT
    )


def test_the_schema_check_really_catches_mistakes():
    collector = _ArgumentCollector()
    visit(parse("query { media(averageScore_gerater: 5, sort: POPULARTY_DESC) { id } }"), collector)
    assert not collector.fields["media"] <= schema.MEDIA_ARGS
    assert not collector.enum_values["sort"] <= schema.MEDIA_SORT


def _field_names(query):
    names = set()

    class Collector(Visitor):
        def enter_field(self, node, *_):
            names.add(node.name.value)

    visit(parse(query), Collector())
    return names


@pytest.mark.parametrize(
    "query", [anilist.Q_MEDIA_BY_SEARCH, anilist.Q_MEDIA_BY_ID, anilist.Q_RELATIONS]
)
def test_related_show_fields_exist_in_the_anilist_schema(query):
    # Media.relations -> MediaConnection.edges -> MediaEdge.{relationType, node}; checked against
    # AniList's reference docs on 2026-11-16.
    names = _field_names(query)
    assert "relations" in names
    assert names <= schema.QUERY_FIELD_NAMES


async def test_catalog_page_reads_the_titles_and_whether_more_follow():
    page = {
        "Page": {
            "pageInfo": {"hasNextPage": True},
            "media": [
                {"id": 1, "title": {"romaji": "A"}},
                None,
                {"id": 2, "title": {"romaji": "B"}},
            ],
        }
    }
    client, session, _ = make_client(lambda q, v: page)
    items, more = await client.catalog_page(3)
    assert [m["id"] for m in items] == [1, 2] and more is True
    assert session.calls[0]["variables"] == {"page": 3}

    client, _, _ = make_client(
        lambda q, v: {"Page": {"pageInfo": {"hasNextPage": False}, "media": []}}
    )
    assert await client.catalog_page(1) == ([], False)
    client, _, _ = make_client(lambda q, v: {"Page": None})
    assert await client.catalog_page(1) == ([], False)


async def test_catalog_pages_wait_their_turn_behind_the_commands():
    client, session, _ = make_client(
        lambda q, v: {"Page": {"pageInfo": {"hasNextPage": True}, "media": []}}, max_per_minute=10
    )
    for _ in range(6):  # low-priority share is 60% of 10
        await client.query("query { x }", {"n": _}, ttl=0)
    with pytest.raises(AniListRateLimited):
        await client.catalog_page(1)


# ---------------------------------------------------------------- characters


def test_character_query_fields_exist_in_the_anilist_schema():
    # Query.Character / Page.characters -> Character.{name, image, description, media};
    # Character.media -> MediaConnection.edges -> MediaEdge.{characterRole, node, voiceActors}.
    for query in (anilist.Q_CHARACTER_SEARCH, anilist.Q_CHARACTER_BY_ID):
        assert _field_names(query) <= schema.CHARACTER_QUERY_FIELD_NAMES


def test_the_voice_actor_queries_ask_for_japanese_and_english():
    assert "language: JAPANESE" in anilist.Q_CHARACTER_BY_ID
    assert "language: ENGLISH" in anilist.Q_CHARACTER_BY_ID


def test_character_voice_actors_come_with_their_ids():
    # the ids are what finds each actor's other characters
    for alias in ("japanese: voiceActors", "english: voiceActors"):
        line = next(line for line in anilist.Q_CHARACTER_BY_ID.splitlines() if alias in line)
        assert "{ id name { full } }" in line


def test_the_voice_actor_query_fields_exist_in_the_anilist_schema():
    # Query.Staff -> Staff.characters -> CharacterConnection.edges -> CharacterEdge.{role,
    # node, media}
    names = _field_names(anilist.Q_STAFF_CHARACTERS)
    assert names <= schema.STAFF_QUERY_FIELD_NAMES
    assert "Staff" in names and "characters" in names


def _found(id, adult=False, nodes=True):
    media = {"nodes": [{"id": id * 10, "title": {"romaji": "Show"}, "isAdult": adult}]}
    return {"id": id, "name": {"full": f"Char {id}"}, "media": media if nodes else {"nodes": []}}


async def test_search_characters_keeps_only_usable_results():
    page = {
        "Page": {
            "characters": [
                _found(1),
                None,
                _found(2, adult=True),  # their most popular anime is adult-only
                _found(3, nodes=False),  # no anime at all (manga only)
                {"id": "x", "name": {"full": "Bad id"}, "media": {"nodes": [{"isAdult": False}]}},
                {"id": 5, "name": {"full": "No media key"}},
                _found(6),
            ]
        }
    }
    client, session, _ = make_client(lambda q, v: page)
    assert [c["id"] for c in await client.search_characters("rem")] == [1, 6]
    assert session.calls[0]["variables"] == {"search": "rem"}
    await client.search_characters("rem")
    assert len(session.calls) == 1  # the same search is answered from the cache
    client, _, _ = make_client(lambda q, v: {"Page": None})
    assert await client.search_characters("rem") == []


def _character(*edges):
    return {"Character": {"id": 7, "name": {"full": "Rem"}, "media": {"edges": list(edges)}}}


def _edge(id, adult=False):
    return {"characterRole": "MAIN", "node": {"id": id, "isAdult": adult}}


async def test_get_character_drops_adult_and_broken_roles():
    data = _character(_edge(1), None, _edge(2, adult=True), {"node": None}, {"node": {}}, _edge(3))
    client, session, _ = make_client(lambda q, v: data)
    character = await client.get_character(7)
    assert [e["node"]["id"] for e in character["media"]["edges"]] == [1, 3]
    assert session.calls[0]["variables"] == {"id": 7}


async def test_get_character_not_found_cases():
    for data in ({"Character": None}, _character(), _character(_edge(1, adult=True))):
        client, _, _ = make_client(lambda q, v, d=data: d)
        with pytest.raises(AniListNotFound):
            await client.get_character(7)
    client, _, _ = make_client(lambda q, v: FakeResponse(404, {"errors": [{"status": 404}]}))
    with pytest.raises(AniListNotFound):
        await client.get_character(7)


# ---------------------------------------------------------------- a voice actor's characters


def _voiced(id, shows=None, name=True, role="MAIN", favourites=None):
    if shows is None:
        shows = [{"id": id * 10, "title": {"romaji": "Show"}, "seasonYear": 2016, "isAdult": False}]
    node = {"id": id, "name": {"full": f"Char {id}"}} if name else {"name": {"full": "No id"}}
    if favourites is not None:
        node["favourites"] = favourites
    return {"role": role, "node": node, "media": shows}


def _staff(*edges):
    return {"Staff": {"id": 99, "characters": {"edges": list(edges)}}}


async def test_get_voiced_characters_keeps_each_character_with_one_open_show():
    adult = {"id": 5, "title": {"romaji": "Adult"}, "isAdult": True}
    open_show = {"id": 6, "title": {"romaji": "Open"}, "isAdult": False}
    data = _staff(
        _voiced(1),
        None,
        {"role": "MAIN", "node": None, "media": [open_show]},
        _voiced(2, shows=[adult]),  # only adult shows: dropped
        _voiced(3, shows=[adult, open_show]),  # the adult one is skipped, the open one kept
        _voiced(4, shows=[]),
        _voiced(5, name=False),
        {"role": "MAIN", "node": {"id": 6, "name": {}}, "media": "broken"},
        {"role": "MAIN", "node": {"id": 7, "name": {}}, "media": 5},
    )
    client, session, _ = make_client(lambda q, v: data)
    edges = await client.get_voiced_characters(99)
    assert [e["node"]["id"] for e in edges] == [1, 3]
    assert [m["id"] for e in edges for m in e["media"]] == [10, 6]
    assert session.calls[0]["variables"] == {"id": 99}
    await client.get_voiced_characters(99)
    assert len(session.calls) == 1  # the same actor is answered from the cache


async def test_get_voiced_characters_copes_with_empty_answers():
    for data in ({"Staff": None}, {"Staff": {"characters": None}}, _staff()):
        client, _, _ = make_client(lambda q, v, d=data: d)
        assert await client.get_voiced_characters(99) == []
    client, _, _ = make_client(lambda q, v: FakeResponse(404, {"errors": [{"status": 404}]}))
    with pytest.raises(AniListNotFound):
        await client.get_voiced_characters(99)


# ---------------------------------------------------------------- several shows by id


async def test_get_media_by_ids_returns_open_shows_keyed_by_id():
    page = {
        "Page": {
            "media": [
                make_media(3),
                None,
                make_media(1, isAdult=True),  # adult-only: left out
                {"title": {"romaji": "No id"}},
                make_media(2),
            ]
        }
    }
    client, session, _ = make_client(lambda q, v: page)
    found = await client.get_media_by_ids([3, 2, 3, 1, "x", True])
    assert sorted(found) == [2, 3]
    assert session.calls[0]["variables"] == {"ids": [1, 2, 3]}  # sorted, no repeats, ints only
    await client.get_media_by_ids([2, 1, 3])  # the same ids in another order: still cached
    assert len(session.calls) == 1


async def test_get_media_by_ids_without_ids_asks_nothing():
    client, session, _ = make_client(lambda q, v: {})
    assert await client.get_media_by_ids([]) == {}
    assert await client.get_media_by_ids([True, "x"]) == {}
    assert session.calls == []
    client, _, _ = make_client(lambda q, v: {"Page": None})
    assert await client.get_media_by_ids([1]) == {}


async def test_get_media_by_ids_asks_for_at_most_50_shows():
    client, session, _ = make_client(lambda q, v: {"Page": {"media": []}})
    await client.get_media_by_ids(list(range(1, 80)))
    assert session.calls[0]["variables"]["ids"] == list(range(1, 51))


async def test_get_voiced_characters_puts_the_most_favourited_first():
    data = _staff(
        _voiced(1, favourites=5),
        _voiced(2),  # no count: counts as 0
        _voiced(3, favourites=900),
        _voiced(4, favourites=5),  # ties keep AniList's order
        _voiced(5, favourites=None),
    )
    client, _, _ = make_client(lambda q, v: data)
    edges = await client.get_voiced_characters(99)
    assert [e["node"]["id"] for e in edges] == [3, 1, 4, 2, 5]


def test_the_voice_actor_query_asks_for_favourites_and_sorts_by_them():
    assert "favourites" in anilist.Q_STAFF_CHARACTERS
    assert "sort: [FAVOURITES_DESC]" in anilist.Q_STAFF_CHARACTERS


# ---------------------------------------------------------------- studios


def test_studio_query_fields_exist_in_the_anilist_schema():
    # Page.studios and Query.Studio -> Studio.{name, isAnimationStudio, favourites, siteUrl, media};
    # Studio.media -> MediaConnection.nodes -> Media.
    for query in (anilist.Q_STUDIO_SEARCH, anilist.Q_STUDIO_POPULAR, anilist.Q_STUDIO):
        assert _field_names(query) <= schema.STUDIO_QUERY_FIELD_NAMES


def test_the_studio_query_asks_for_main_studio_shows_only():
    assert "isMain: true" in anilist.Q_STUDIO
    assert "$sort: [MediaSort]" in anilist.Q_STUDIO
    assert "perPage: 25" in anilist.Q_STUDIO  # Studio.media allows 25 at most


def test_every_studio_sort_is_a_real_anilist_media_sort():
    assert set(anilist.STUDIO_SORTS.values()) <= schema.MEDIA_SORT
    assert set(anilist.STUDIO_SORTS) == {"POPULARITY", "SCORE", "NEWEST"}


def _studio_show(id, *, format="TV", adult=False, score=None, popularity=None, year=None, **extra):
    show = {
        "id": id,
        "title": {"romaji": f"Show {id}"},
        "format": format,
        "isAdult": adult,
        "averageScore": score,
        "popularity": popularity,
        "startDate": {"year": year, "month": None, "day": None},
    }
    show.update(extra)
    return show


def _studio(*shows, id=7, name="Studio Seven"):
    media = {"nodes": list(shows)}
    studio = {"id": id, "name": name, "siteUrl": "https://anilist.co/studio/7", "favourites": 99}
    return {"Studio": {**studio, "media": media}}


async def test_search_studios_keeps_only_animation_studios_with_an_id_and_a_name():
    page = {
        "Page": {
            "studios": [
                {"id": 1, "name": "Madhouse", "isAnimationStudio": True},
                None,
                {"id": 2, "name": "Aniplex", "isAnimationStudio": False},  # a producer
                {"id": 3, "name": "   ", "isAnimationStudio": True},
                {"id": "x", "name": "Bad id", "isAnimationStudio": True},
                {"id": True, "name": "Bool id", "isAnimationStudio": True},
                {"id": 6, "name": "No flag"},
                {"id": 7, "isAnimationStudio": True},
            ]
        }
    }
    client, session, _ = make_client(lambda q, v: page)
    found = await client.search_studios("mad")
    assert [s["id"] for s in found] == [1, 6]
    assert session.calls[0]["variables"] == {"search": "mad"}
    await client.search_studios("mad")  # cached
    assert len(session.calls) == 1
    client, _, _ = make_client(lambda q, v: {"Page": None})
    assert await client.search_studios("x") == []


async def test_get_studio_asks_for_the_order_and_drops_adult_and_odd_formats():
    data = _studio(
        _studio_show(1, popularity=50),
        None,
        _studio_show(2, adult=True, popularity=900),  # adult-only: left out
        _studio_show(3, format="MUSIC", popularity=800),  # not a show: left out
        _studio_show(4, format="SPECIAL", popularity=700),
        _studio_show(5, format=None, popularity=600),
        _studio_show(1, popularity=50),  # the same show twice
        {"title": {"romaji": "No id"}, "format": "TV"},
        _studio_show(6, format="MOVIE", popularity=60),
    )
    client, session, _ = make_client(lambda q, v: data)
    studio = await client.get_studio(7)
    assert [s["id"] for s in studio["shows"]] == [6, 1]
    assert studio["name"] == "Studio Seven" and studio["favourites"] == 99
    assert studio["id"] == 7 and studio["siteUrl"] == "https://anilist.co/studio/7"
    assert session.calls[0]["variables"] == {"id": 7, "sort": ["POPULARITY_DESC"]}
    await client.get_studio(7, "SCORE")
    assert session.calls[1]["variables"] == {"id": 7, "sort": ["SCORE_DESC"]}
    await client.get_studio(7, "NEWEST")
    assert session.calls[2]["variables"]["sort"] == ["START_DATE_DESC"]
    await client.get_studio(7, "nonsense")  # an unknown order is the popularity one (cached)
    assert len(session.calls) == 3


async def test_get_studio_orders_the_shows_itself():
    data = _studio(
        _studio_show(1, score=80, popularity=10, year=2020),
        _studio_show(2, score=None, popularity=999, year=None),
        _studio_show(3, score=90, popularity=5, year=2024),
        _studio_show(4, score=80, popularity=30, year=2022),
    )
    client, _, _ = make_client(lambda q, v: data)
    ids = lambda studio: [s["id"] for s in studio["shows"]]  # noqa: E731
    assert ids(await client.get_studio(7, "POPULARITY")) == [2, 4, 1, 3]
    assert ids(await client.get_studio(7, "SCORE")) == [3, 4, 1, 2]  # equal scores: more popular
    assert ids(await client.get_studio(7, "NEWEST")) == [3, 4, 1, 2]  # undated shows go last


def test_order_shows_by_release_date_uses_month_and_day_and_keeps_ties_stable():
    def show(id, year, month=None, day=None, popularity=0):
        return {
            "id": id,
            "popularity": popularity,
            "startDate": {"year": year, "month": month, "day": day},
        }

    shows = [
        show(1, 2023, 1, 5),
        show(2, 2023, 11, 2),
        show(3, 2023, 11, 20),
        show(4, 2023),  # only a year: counts as the end of that year
        show(5, 2022, 12, 31),
        show(6, None),
        {"id": 7},  # no date at all
        show(8, 2023, 1, 5, popularity=5),  # same day as 1: the more popular one first
    ]
    ordered = [s["id"] for s in anilist.order_shows(shows, "NEWEST")]
    assert ordered == [4, 3, 2, 8, 1, 5, 6, 7]


async def test_get_studio_raises_not_found_for_an_unknown_studio():
    for data in ({"Studio": None}, {}, {"Studio": {"name": "No id"}}, {"Studio": {"id": "7"}}):
        client, _, _ = make_client(lambda q, v, data=data: data)
        with pytest.raises(AniListNotFound):
            await client.get_studio(7)


async def test_get_studio_copes_with_a_studio_without_shows():
    for media in (None, {}, {"nodes": None}, {"nodes": []}):
        data = {"Studio": {"id": 7, "name": "Empty", "media": media}}
        client, _, _ = make_client(lambda q, v, data=data: data)
        studio = await client.get_studio(7)
        assert studio["shows"] == [] and studio["name"] == "Empty"


async def test_popular_studios_returns_a_page_of_animation_studios_and_whether_more_follow():
    page = {
        "Page": {
            "pageInfo": {"hasNextPage": True},
            "studios": [
                {"id": 1, "name": "MAPPA", "isAnimationStudio": True, "favourites": 9},
                None,
                {"id": 2, "name": "Aniplex", "isAnimationStudio": False},  # a producer
                {"id": "x", "name": "Bad id", "isAnimationStudio": True},
                {"id": 3, "name": " ", "isAnimationStudio": True},
                {"id": 4, "name": "Bones"},
            ],
        }
    }
    client, session, _ = make_client(lambda q, v: page)
    studios, more = await client.popular_studios(2)
    assert [s["id"] for s in studios] == [1, 4] and more is True
    assert session.calls[0]["variables"] == {"page": 2}
    client, _, _ = make_client(lambda q, v: {"Page": {"pageInfo": {"hasNextPage": False}}})
    assert await client.popular_studios(1) == ([], False)
    client, _, _ = make_client(lambda q, v: {"Page": None})
    assert await client.popular_studios(1) == ([], False)


async def test_popular_studios_wait_their_turn_behind_the_commands():
    client, _, _ = make_client(
        lambda q, v: {"Page": {"pageInfo": {"hasNextPage": True}, "studios": []}},
        max_per_minute=10,
    )
    for n in range(6):  # low-priority share is 60% of 10
        await client.query("query { x }", {"n": n}, ttl=0)
    with pytest.raises(AniListRateLimited):
        await client.popular_studios(1)


def test_the_popular_studios_query_sorts_by_favourites_and_stays_in_the_schema():
    assert "sort: [FAVOURITES_DESC]" in anilist.Q_STUDIO_POPULAR
    assert "FAVOURITES_DESC" in schema.STUDIO_SORT


# ---------------------------------------------------------------- /top and /random-char


def test_the_top_query_only_declares_the_filters_in_use():
    bare = anilist.build_top_query(genre=False, format=False, min_popularity=False)
    assert "$genre" not in bare and "$format" not in bare and "$minPopularity" not in bare
    assert "format_in: [TV, TV_SHORT, MOVIE, OVA, ONA]" in bare
    full = anilist.build_top_query(genre=True, format=True, min_popularity=True)
    assert "$genre: String" in full and "genre: $genre" in full
    assert "$format: MediaFormat" in full and "format: $format" in full
    assert "format_in" not in full  # a chosen format replaces the default list
    assert "popularity_greater: $minPopularity" in full
    for query in TOP_QUERIES:
        assert "isAdult: false" in query and "type: ANIME" in query
        assert f"perPage: {anilist.TOP_SIZE}" in query


def test_the_top_and_random_character_queries_stay_in_the_anilist_schema():
    for query in TOP_QUERIES:
        assert _field_names(query) <= schema.QUERY_FIELD_NAMES | {"trending"}
    assert _field_names(anilist.Q_CHARACTER_POPULAR) <= schema.CHARACTER_QUERY_FIELD_NAMES
    assert set(anilist.TOP_SORTS.values()) <= schema.MEDIA_SORT
    assert set(anilist.TOP_FORMATS) <= schema.MEDIA_FORMAT
    assert set(anilist.TOP_SORTS) == {"SCORE", "POPULARITY", "TRENDING"}
    assert "sort: [FAVOURITES_DESC]" in anilist.Q_CHARACTER_POPULAR
    assert "trending" in anilist.TOP_FRAGMENT  # Media.trending, which the Trending order needs


def _top_show(id, *, score=None, popularity=None, trending=None, adult=False):
    return make_media(
        id, averageScore=score, popularity=popularity, trending=trending, isAdult=adult
    )


async def test_top_asks_for_the_order_and_the_filters_and_returns_ten_at_most():
    shows = [_top_show(i, score=50 + i, popularity=10000 + i) for i in range(1, 13)]
    client, session, _ = make_client(lambda q, v: {"Page": {"media": shows}})
    result = await client.top("SCORE", genre="Action", format="MOVIE")
    assert len(result) == 10
    assert [s["id"] for s in result] == list(range(12, 2, -1))
    sent = session.calls[0]
    assert sent["variables"] == {
        "sort": ["SCORE_DESC"],
        "genre": "Action",
        "format": "MOVIE",
        "minPopularity": anilist.TOP_MIN_POPULARITY,
    }
    assert "$genre" in sent["query"] and "$format" in sent["query"]


async def test_top_by_popularity_or_trending_sends_no_popularity_floor():
    client, session, _ = make_client(lambda q, v: {"Page": {"media": []}})
    assert await client.top("POPULARITY") == []
    assert await client.top("TRENDING") == []
    assert session.calls[0]["variables"] == {"sort": ["POPULARITY_DESC"]}
    assert session.calls[1]["variables"] == {"sort": ["TRENDING_DESC"]}
    assert all("$minPopularity" not in c["query"] for c in session.calls)


async def test_top_treats_an_unknown_order_as_score_and_ignores_an_unknown_format():
    client, session, _ = make_client(lambda q, v: {"Page": {"media": []}})
    await client.top("NONSENSE", format="SPECIAL")
    variables = session.calls[0]["variables"]
    assert variables["sort"] == ["SCORE_DESC"] and "format" not in variables


async def test_top_drops_adult_and_odd_entries_and_orders_the_rest_itself():
    page = {
        "Page": {
            "media": [
                _top_show(1, score=90, popularity=100),
                _top_show(2, score=95, popularity=100, adult=True),
                _top_show(3, score=None, popularity=999),
                None,
                {"id": "x", "title": {}},
                _top_show(4, score=90, popularity=500),
            ]
        }
    }
    client, _, _ = make_client(lambda q, v: page)
    result = await client.top("SCORE")
    assert [s["id"] for s in result] == [4, 1, 3]  # tie on 90 goes to the more popular show


def test_order_top_by_each_sort():
    shows = [
        _top_show(1, score=80, popularity=300, trending=5),
        _top_show(2, score=90, popularity=100, trending=50),
        _top_show(3, score=None, popularity=200, trending=None),
        _top_show(4, score=80, popularity=400, trending=5),
    ]
    ids = lambda sort: [s["id"] for s in anilist.order_top(shows, sort)]  # noqa: E731
    assert ids("SCORE") == [2, 4, 1, 3]
    assert ids("POPULARITY") == [4, 1, 3, 2]
    assert ids("TRENDING") == [2, 4, 1, 3]  # tie on 5 goes to popularity; no trending last


async def test_top_is_cached_for_an_hour_and_asks_again_per_order():
    client, session, clock = make_client(lambda q, v: {"Page": {"media": []}})
    await client.top("SCORE")
    await client.top("SCORE")
    assert len(session.calls) == 1
    await client.top("POPULARITY")
    assert len(session.calls) == 2
    clock.advance(3601)
    await client.top("SCORE")
    assert len(session.calls) == 3


def _popular_character(id, *, adult=False, nodes=True):
    media = {"nodes": [{"id": 1, "isAdult": adult, "title": {"romaji": "X"}}] if nodes else []}
    return {"id": id, "name": {"full": f"Char {id}"}, "favourites": 5, "media": media}


async def test_popular_characters_returns_a_page_without_adult_or_homeless_characters():
    page = {
        "Page": {
            "characters": [
                _popular_character(1),
                _popular_character(2, adult=True),
                _popular_character(3, nodes=False),
                None,
                {"id": "x", "media": {"nodes": [{"id": 1, "isAdult": False}]}},
                _popular_character(4),
            ]
        }
    }
    client, session, _ = make_client(lambda q, v: page)
    assert [c["id"] for c in await client.popular_characters(7)] == [1, 4]
    assert session.calls[0]["variables"] == {"page": 7}
    client, _, _ = make_client(lambda q, v: {"Page": None})
    assert await client.popular_characters(1) == []


async def test_a_page_of_popular_characters_is_cached_for_an_hour():
    page = {"Page": {"characters": [_popular_character(1)]}}
    client, session, clock = make_client(lambda q, v: page)
    await client.popular_characters(3)
    await client.popular_characters(3)
    assert len(session.calls) == 1
    await client.popular_characters(4)
    assert len(session.calls) == 2
    clock.advance(3601)
    await client.popular_characters(3)
    assert len(session.calls) == 3


async def test_character_page_reads_the_characters_and_whether_more_follow():
    def person(id, adult=False):
        return {"id": id, "media": {"nodes": [{"id": id, "isAdult": adult}]}}

    page = {
        "Page": {
            "pageInfo": {"hasNextPage": True},
            "characters": [person(1), person(2, adult=True), None, person(3)],
        }
    }
    client, session, _ = make_client(lambda q, v: page)
    characters, more = await client.character_page(7)
    assert [c["id"] for c in characters] == [1, 3] and more is True  # adult-only one dropped
    assert session.calls[0]["variables"] == {"page": 7}

    client, _, _ = make_client(
        lambda q, v: {"Page": {"pageInfo": {"hasNextPage": False}, "characters": []}}
    )
    assert await client.character_page(1) == ([], False)
    client, _, _ = make_client(lambda q, v: {"Page": None})
    assert await client.character_page(1) == ([], False)


async def test_character_pages_wait_their_turn_behind_the_commands():
    client, _, _ = make_client(
        lambda q, v: {"Page": {"pageInfo": {"hasNextPage": True}, "characters": []}},
        max_per_minute=10,
    )
    for n in range(6):  # low-priority share is 60% of 10
        await client.query("query { x }", {"n": n}, ttl=0)
    with pytest.raises(AniListRateLimited):
        await client.character_page(1)


async def test_the_background_character_pages_are_not_cached():
    calls = []

    def handler(query, variables):
        calls.append(variables["page"])
        return {"Page": {"pageInfo": {"hasNextPage": True}, "characters": []}}

    client, _, clock = make_client(handler)
    await client.character_page(2)
    clock.advance(5)
    await client.character_page(2)
    assert calls == [2, 2]  # the background list always asks again


def test_the_character_lookup_asks_for_nicknames_so_guess_character_can_hide_them():
    assert "name { full native alternative }" in anilist.Q_CHARACTER_BY_ID

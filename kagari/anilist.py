"""A small AniList GraphQL client: caching, a local request budget, and clear error types.

AniList's limit is 90 requests/minute normally, and it has been temporarily degraded to 30/minute.
Going over triggers a one-minute timeout, so this client counts its own requests and refuses to send
more than `max_per_minute`, and it caches answers so repeated questions cost nothing.
"""

import asyncio
import copy
import json
import logging
import math
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Optional

import aiohttp

API_URL = "https://graphql.anilist.co"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=8)
# Autocomplete may only use this share of the per-minute budget, so typing in a box can't starve
# the real commands.
LOW_PRIORITY_SHARE = 0.6

log = logging.getLogger(__name__)

Json = dict[str, Any]


# ---------------------------------------------------------------- errors


class AniListError(Exception):
    """Anything that went wrong talking to AniList."""


class AniListNotFound(AniListError):
    """The thing asked for does not exist (or is adult-only and filtered out)."""


class AniListUnavailable(AniListError):
    """Network problem, timeout, 5xx, or the API is switched off."""


class AniListRateLimited(AniListError):
    """Too many requests, either by AniList's count or ours."""

    def __init__(self, retry_after: int):
        super().__init__(f"Rate limited; retry in {retry_after}s")
        self.retry_after = retry_after


# ---------------------------------------------------------------- queries

MEDIA_FRAGMENT = """
fragment MediaFields on Media {
  id
  siteUrl
  title { romaji english native }
  synonyms
  description(asHtml: false)
  format
  status
  episodes
  duration
  season
  seasonYear
  averageScore
  popularity
  genres
  isAdult
  startDate { year month day }
  coverImage { large color }
  studios(isMain: true) { nodes { name } }
  nextAiringEpisode { airingAt episode }
}
"""

# Related shows. Only the detail queries and the series walk ask for these, so recommendations,
# trivia and the airing list stay small.
RELATIONS_FIELDS = """
relations {
  edges {
    relationType
    node {
      id
      type
      format
      status
      episodes
      seasonYear
      isAdult
      title { romaji english }
      startDate { year month day }
    }
  }
}
"""

Q_MEDIA_BY_SEARCH = (
    "query ($search: String) {"
    " Media(search: $search, type: ANIME, isAdult: false) { ...MediaFields "
    + RELATIONS_FIELDS
    + " } }"
    + MEDIA_FRAGMENT
)

Q_MEDIA_BY_ID = (
    "query ($id: Int) { Media(id: $id, type: ANIME) { ...MediaFields "
    + RELATIONS_FIELDS
    + " } }"
    + MEDIA_FRAGMENT
)

# The relations of up to 50 anime at once: one request per step when walking a series.
Q_RELATIONS = (
    "query ($ids: [Int]) { Page(page: 1, perPage: 50) {"
    " media(id_in: $ids, type: ANIME, isAdult: false) { id " + RELATIONS_FIELDS + " } } }"
)

Q_AUTOCOMPLETE = """
query ($search: String) {
  Page(page: 1, perPage: 10) {
    media(search: $search, type: ANIME, isAdult: false, sort: SEARCH_MATCH) {
      id
      title { romaji english }
      seasonYear
      format
    }
  }
}
"""

Q_AIRING = """
query ($start: Int, $end: Int, $page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    airingSchedules(airingAt_greater: $start, airingAt_lesser: $end, sort: TIME) {
      airingAt
      episode
      media {
        id
        siteUrl
        title { romaji english }
        popularity
        averageScore
        episodes
        genres
        isAdult
        format
        coverImage { large color }
      }
    }
  }
}
"""

Q_POPULAR = """
query ($page: Int) {
  Page(page: $page, perPage: 50) {
    media(type: ANIME, isAdult: false, format_in: [TV, MOVIE], sort: POPULARITY_DESC) {
      id
      siteUrl
      title { romaji english native }
      synonyms
      description(asHtml: false)
      coverImage { large color }
    }
  }
}
"""


# The shows of one season, most popular first. Variables: $season (WINTER, SPRING, SUMMER, FALL)
# and $year. One page of 50 is enough for the 25 the command shows.
Q_SEASON = """
query ($season: MediaSeason, $year: Int) {
  Page(page: 1, perPage: 50) {
    media(
      season: $season, seasonYear: $year, type: ANIME, isAdult: false,
      format_in: [TV, TV_SHORT, MOVIE, OVA, ONA], sort: POPULARITY_DESC
    ) {
      id
      siteUrl
      title { romaji english native }
      format
      status
      episodes
      averageScore
      popularity
      genres
      isAdult
      startDate { year month day }
      coverImage { large color }
    }
  }
}
"""


# Several shows by id, with the same fields as a /season card. Used by /watchlist list, which
# shows one page of up to 5 shows at a time.
Q_MEDIA_BY_IDS = """
query ($ids: [Int]) {
  Page(page: 1, perPage: 50) {
    media(id_in: $ids, type: ANIME) {
      id
      siteUrl
      title { romaji english native }
      format
      status
      episodes
      averageScore
      genres
      isAdult
      startDate { year month day }
      coverImage { large color }
    }
  }
}
"""


# Characters matching a name, best name match first. Each comes with its single most popular
# anime, which tells apart characters who share a name and lets adult-only ones be dropped.
Q_CHARACTER_SEARCH = """
query ($search: String) {
  Page(page: 1, perPage: 25) {
    characters(search: $search, sort: [SEARCH_MATCH]) {
      id
      name { full native alternative }
      favourites
      media(type: ANIME, sort: [POPULARITY_DESC], perPage: 1) {
        nodes { id title { romaji english } seasonYear isAdult }
      }
    }
  }
}
"""

# One character in full: the description and, for each anime they appear in (most popular
# first, 25 at most), their role and their Japanese and English voice actors.
Q_CHARACTER_BY_ID = """
query ($id: Int) {
  Character(id: $id) {
    id
    siteUrl
    favourites
    description(asHtml: false)
    name { full native }
    image { large }
    media(type: ANIME, sort: [POPULARITY_DESC], perPage: 25) {
      edges {
        characterRole
        node { id title { romaji english } format seasonYear isAdult }
        japanese: voiceActors(language: JAPANESE) { id name { full } }
        english: voiceActors(language: ENGLISH) { id name { full } }
      }
    }
  }
}
"""

# The characters one voice actor plays (most favourited first, 25 at most), each with the show the
# actor voiced them in. `Staff.characters` lists characters the person voices, in any language.
Q_STAFF_CHARACTERS = """
query ($id: Int) {
  Staff(id: $id) {
    id
    characters(sort: [FAVOURITES_DESC], perPage: 25) {
      edges {
        role
        node { id name { full } favourites }
        media { id title { romaji english } seasonYear isAdult }
      }
    }
  }
}
"""


# One page of the local catalog: the most popular anime first, just the fields searching and
# random picks need. AniList's own `search:` only matches whole words, so the bot keeps its own
# list and matches titles itself (see kagari/catalog.py).
Q_CATALOG = """
query ($page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    media(
      type: ANIME
      isAdult: false
      format_in: [TV, TV_SHORT, MOVIE, OVA, ONA, SPECIAL]
      sort: POPULARITY_DESC
    ) {
      id
      title { romaji english }
      synonyms
      seasonYear
      format
      genres
      averageScore
      episodes
    }
  }
}
"""


def build_discover_query(*, genre: bool, min_score: bool, max_episodes: bool) -> str:
    """The recommendation query. Only filters in use are declared, so no null arguments are sent."""
    declarations = ["$page: Int"]
    arguments = [
        "type: ANIME",
        "isAdult: false",
        "format_in: [TV, MOVIE, OVA, ONA]",
        "sort: POPULARITY_DESC",
    ]
    if genre:
        declarations.append("$genre: String")
        arguments.append("genre: $genre")
    if min_score:
        declarations.append("$minScore: Int")
        arguments.append("averageScore_greater: $minScore")
    if max_episodes:
        declarations.append("$maxEpisodes: Int")
        arguments.append("episodes_lesser: $maxEpisodes")
    return (
        f"query ({', '.join(declarations)}) {{"
        f" Page(page: $page, perPage: 50) {{"
        f" media({', '.join(arguments)}) {{ ...MediaFields }} }} }}" + MEDIA_FRAGMENT
    )


# ---------------------------------------------------------------- helpers


class TTLCache:
    """A tiny in-memory cache whose entries expire."""

    def __init__(self, max_size: int = 512, clock: Callable[[], float] = time.monotonic):
        self._items: dict[Any, tuple[float, Any]] = {}
        self._max_size = max_size
        self._clock = clock

    def get(self, key: Any) -> tuple[bool, Any]:
        entry = self._items.get(key)
        if entry is None:
            return False, None
        expires, value = entry
        if expires <= self._clock():
            del self._items[key]
            return False, None
        return True, value

    def set(self, key: Any, value: Any, ttl: float) -> None:
        self._items.pop(key, None)
        self._items[key] = (self._clock() + ttl, value)
        if len(self._items) > self._max_size:
            now = self._clock()
            for stale in [k for k, (exp, _) in self._items.items() if exp <= now]:
                del self._items[stale]
        while len(self._items) > self._max_size:
            del self._items[next(iter(self._items))]  # oldest first

    def __len__(self) -> int:
        return len(self._items)


class RateBudget:
    """Counts requests in a sliding window."""

    def __init__(
        self, limit: int, window: float = 60.0, clock: Callable[[], float] = time.monotonic
    ):
        self.limit = limit
        self._window = window
        self._clock = clock
        self._stamps: deque[float] = deque()

    def _prune(self) -> None:
        cutoff = self._clock() - self._window
        while self._stamps and self._stamps[0] <= cutoff:
            self._stamps.popleft()

    def used(self) -> int:
        self._prune()
        return len(self._stamps)

    def retry_after(self) -> int:
        """Seconds until a request is allowed again (0 if one is allowed now)."""
        self._prune()
        if len(self._stamps) < self.limit:
            return 0
        return max(1, math.ceil(self._window - (self._clock() - self._stamps[0])))

    def record(self) -> None:
        self._stamps.append(self._clock())


def _parse_retry_after(value: Optional[str], default: int = 60) -> int:
    try:
        seconds = int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(1, min(seconds, 3600))


def _page_items(data: Json, field: str) -> list[Json]:
    page = data.get("Page") or {}
    return [item for item in (page.get(field) or []) if item]


def _has_open_anime_role(character: Json) -> bool:
    """True when the character has an id and their most popular anime is not adult-only."""
    if not isinstance(character.get("id"), int):
        return False
    nodes = (character.get("media") or {}).get("nodes") or []
    first = nodes[0] if nodes else None
    return isinstance(first, dict) and not first.get("isAdult")


# ---------------------------------------------------------------- client


class AniListClient:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        max_per_minute: int = 25,
        clock: Callable[[], float] = time.monotonic,
        url: str = API_URL,
    ):
        self._session = session
        self._url = url
        self._clock = clock
        self._cache = TTLCache(clock=clock)
        self._budget = RateBudget(max_per_minute, clock=clock)
        self._blocked_until = 0.0  # set when AniList itself said 429

    async def query(
        self,
        query: str,
        variables: Optional[Json] = None,
        *,
        ttl: float = 300,
        low_priority: bool = False,
    ) -> Json:
        """Run a GraphQL query and return its `data`. Raises an AniListError subclass on failure."""
        variables = variables or {}
        key = (query, json.dumps(variables, sort_keys=True))

        hit, cached = self._cache.get(key)
        if hit:
            return copy.deepcopy(cached)

        now = self._clock()
        if self._blocked_until > now:
            raise AniListRateLimited(math.ceil(self._blocked_until - now))
        low_priority_cap = max(1, int(self._budget.limit * LOW_PRIORITY_SHARE))
        if low_priority and self._budget.used() >= low_priority_cap:
            raise AniListRateLimited(self._budget.retry_after() or 1)
        wait = self._budget.retry_after()
        if wait:
            raise AniListRateLimited(wait)

        self._budget.record()
        data = await self._post(query, variables)
        self._cache.set(key, data, ttl)
        return copy.deepcopy(data)

    async def _post(self, query: str, variables: Json) -> Json:
        try:
            async with self._session.post(
                self._url,
                json={"query": query, "variables": variables},
                headers={"Accept": "application/json"},
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                status = resp.status
                retry_header = resp.headers.get("Retry-After")
                try:
                    payload = await resp.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    payload = None
        except asyncio.TimeoutError as exc:
            raise AniListUnavailable("Request to AniList timed out") from exc
        except aiohttp.ClientError as exc:
            raise AniListUnavailable(f"Could not reach AniList: {exc}") from exc

        if status == 429:
            seconds = _parse_retry_after(retry_header)
            self._blocked_until = self._clock() + seconds
            raise AniListRateLimited(seconds)

        errors = payload.get("errors") if isinstance(payload, dict) else None
        errors = [e for e in (errors or []) if isinstance(e, dict)]

        if status == 404 or any(e.get("status") == 404 for e in errors):
            raise AniListNotFound("Not found")
        if status in (401, 403) or status >= 500:
            raise AniListUnavailable(f"AniList returned HTTP {status}")
        if errors:
            raise AniListError(str(errors[0].get("message") or "Unknown AniList error"))
        if status != 200:
            raise AniListUnavailable(f"AniList returned HTTP {status}")

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise AniListUnavailable("AniList sent a response I couldn't read")
        return data

    # ---- the questions the bot actually asks

    async def get_by_search(self, search: str) -> Json:
        data = await self.query(Q_MEDIA_BY_SEARCH, {"search": search}, ttl=3600)
        return self._require_media(data)

    async def get_by_id(self, media_id: int) -> Json:
        data = await self.query(Q_MEDIA_BY_ID, {"id": media_id}, ttl=3600)
        return self._require_media(data)

    @staticmethod
    def _require_media(data: Json) -> Json:
        media = data.get("Media")
        if not media or media.get("isAdult"):
            raise AniListNotFound("No matching anime")
        return media

    async def autocomplete(self, search: str) -> list[Json]:
        data = await self.query(Q_AUTOCOMPLETE, {"search": search}, ttl=600, low_priority=True)
        return _page_items(data, "media")

    async def get_relations(self, ids: list[int]) -> list[Json]:
        """Id and relations for up to 50 anime in one request (used to walk a series).

        Low priority: counting seasons is a nice extra, so it must not use up the budget that
        the commands themselves need.
        """
        wanted = sorted({int(i) for i in ids})[:50]
        data = await self.query(Q_RELATIONS, {"ids": wanted}, ttl=3600, low_priority=True)
        return _page_items(data, "media")

    async def discover(
        self,
        *,
        genre: Optional[str] = None,
        min_score: Optional[int] = None,
        max_episodes: Optional[int] = None,
        page: int = 1,
    ) -> list[Json]:
        """One page (up to 50) of popular anime matching the filters. Scores are on a 1-10 scale."""
        variables: Json = {"page": page}
        if genre:
            variables["genre"] = genre
        if min_score:
            variables["minScore"] = max(0, min_score * 10 - 1)  # AniList's _greater is exclusive
        if max_episodes:
            variables["maxEpisodes"] = max_episodes + 1  # AniList's _lesser is exclusive
        query = build_discover_query(
            genre="genre" in variables,
            min_score="minScore" in variables,
            max_episodes="maxEpisodes" in variables,
        )
        data = await self.query(query, variables, ttl=3600)
        return _page_items(data, "media")

    async def airing(self, start: int, end: int, *, max_pages: int) -> tuple[list[Json], bool]:
        """Episodes airing in [start, end) as unix seconds. Returns (entries, was_cut_off)."""
        entries: list[Json] = []
        for page in range(1, max_pages + 1):
            data = await self.query(
                Q_AIRING,
                # AniList's _greater / _lesser are exclusive, so widen the start by one second.
                {"start": start - 1, "end": end, "page": page},
                ttl=600,
            )
            block = data.get("Page") or {}
            for item in block.get("airingSchedules") or []:
                media = (item or {}).get("media")
                if not media or media.get("isAdult"):
                    continue
                entries.append(item)
            if not (block.get("pageInfo") or {}).get("hasNextPage"):
                return entries, False
        return entries, True

    async def season(self, season: str, year: int) -> list[Json]:
        """The shows of one season (up to 50, most popular first). Adult titles are left out."""
        data = await self.query(Q_SEASON, {"season": season, "year": year}, ttl=3600)
        return [m for m in _page_items(data, "media") if not m.get("isAdult")]

    async def get_media_by_ids(self, ids: list[int]) -> dict[int, Json]:
        """Up to 50 shows by id, as {id: media}. Unknown and adult-only ones are simply missing."""
        wanted = sorted({i for i in ids if isinstance(i, int) and not isinstance(i, bool)})[:50]
        if not wanted:
            return {}
        data = await self.query(Q_MEDIA_BY_IDS, {"ids": wanted}, ttl=3600)
        return {
            m["id"]: m
            for m in _page_items(data, "media")
            if isinstance(m.get("id"), int) and not m.get("isAdult")
        }

    async def search_characters(self, search: str) -> list[Json]:
        """Up to 25 characters matching a name, best match first. Adult-only ones are left out."""
        data = await self.query(Q_CHARACTER_SEARCH, {"search": search}, ttl=3600)
        return [c for c in _page_items(data, "characters") if _has_open_anime_role(c)]

    async def get_character(self, character_id: int) -> Json:
        """One character with their anime roles (adult titles removed).

        Raises AniListNotFound when there is no such character or none of their roles is left.
        """
        data = await self.query(Q_CHARACTER_BY_ID, {"id": character_id}, ttl=3600)
        character = data.get("Character")
        if not isinstance(character, dict):
            raise AniListNotFound("No matching character")
        block = character.get("media") or {}
        edges = [
            edge
            for edge in block.get("edges") or []
            if isinstance(edge, dict)
            and isinstance(edge.get("node"), dict)
            and isinstance(edge["node"].get("id"), int)
            and not edge["node"].get("isAdult")
        ]
        if not edges:
            raise AniListNotFound("No matching character")
        character["media"] = {"edges": edges}
        return character

    async def get_voiced_characters(self, staff_id: int) -> list[Json]:
        """The characters a voice actor plays, most favourited first (adult-only shows removed).

        AniList is asked for them in that order, and they are sorted again here so the order never
        depends on that.

        Each item is `{"role", "node": {"id", "name"}, "media": [the first open show]}`. An actor
        AniList does not know raises AniListNotFound.
        """
        data = await self.query(Q_STAFF_CHARACTERS, {"id": staff_id}, ttl=3600)
        block = (data.get("Staff") or {}).get("characters") or {}
        result = []
        for edge in block.get("edges") or []:
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict) or not isinstance(node.get("id"), int):
                continue
            media = edge.get("media")
            shows = [
                m
                for m in (media if isinstance(media, list) else [])
                if isinstance(m, dict) and isinstance(m.get("id"), int) and not m.get("isAdult")
            ]
            if shows:
                result.append({"role": edge.get("role"), "node": node, "media": shows[:1]})
        result.sort(key=lambda e: -(e["node"].get("favourites") or 0))  # stable: ties keep order
        return result

    async def popular_media(self, page: int) -> list[Json]:
        data = await self.query(Q_POPULAR, {"page": page}, ttl=3600)
        return _page_items(data, "media")

    async def catalog_page(self, page: int) -> tuple[list[Json], bool]:
        """One catalog page (50 titles) and whether more follow. Low priority, not cached."""
        data = await self.query(Q_CATALOG, {"page": page}, ttl=1, low_priority=True)
        block = data.get("Page") or {}
        return _page_items(data, "media"), bool((block.get("pageInfo") or {}).get("hasNextPage"))

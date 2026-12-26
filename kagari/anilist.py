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

# The episodes of some chosen shows that aired in a window (/notify's background check). Variables:
# $ids (AniList media ids), $start and $end (unix seconds) and $page.
Q_AIRING_FOR = """
query ($ids: [Int], $start: Int, $end: Int, $page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    airingSchedules(
      mediaId_in: $ids, airingAt_greater: $start, airingAt_lesser: $end, sort: TIME
    ) {
      airingAt
      episode
      media {
        id
        siteUrl
        title { romaji english }
        episodes
        status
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
      nextAiringEpisode { episode airingAt }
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
    name { full native alternative }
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

# The fields of a /top card: the same as a /season card, plus how popular and how trending it is.
TOP_FRAGMENT = """
fragment TopFields on Media {
  id
  siteUrl
  title { romaji english native }
  format
  status
  episodes
  averageScore
  popularity
  trending
  genres
  isAdult
  startDate { year month day }
  coverImage { large color }
}
"""

# One page of the most favourited characters, with their single most popular anime (as in
# Q_CHARACTER_SEARCH, to tell apart namesakes and drop adult-only ones). /random-char uses it to
# build its local list of 5,000 (and, until that is built, rolls a page of the top 1,000).
Q_CHARACTER_POPULAR = """
query ($page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    characters(sort: [FAVOURITES_DESC]) {
      id
      name { full }
      favourites
      media(type: ANIME, sort: [POPULARITY_DESC], perPage: 1) {
        nodes { id title { romaji english } seasonYear isAdult }
      }
    }
  }
}
"""

# The orders /top offers, the AniList sort each one asks for, and the formats it can narrow to.
TOP_SORTS = {"SCORE": "SCORE_DESC", "POPULARITY": "POPULARITY_DESC", "TRENDING": "TRENDING_DESC"}
TOP_FORMATS = ("TV", "MOVIE", "OVA", "ONA")
TOP_SIZE = 10
# By score, a show needs this many people listing it, so one with a perfect score from a handful of
# fans does not win. (AniList's `popularity` is the number of lists a show is on.)
TOP_MIN_POPULARITY = 5000
RANDOM_CHARACTER_PAGES = 20  # pages of 50: the 1,000 most favourited characters


def build_top_query(*, genre: bool, format: bool, min_popularity: bool, adult: bool = False) -> str:
    """The /top query. Only the filters in use are declared, so no null arguments are sent.

    `adult` asks for adult-flagged shows only (/nsfw top); otherwise they are left out.
    """
    declarations = ["$sort: [MediaSort]"]
    arguments = ["type: ANIME", f"isAdult: {'true' if adult else 'false'}", "sort: $sort"]
    if format:
        declarations.append("$format: MediaFormat")
        arguments.append("format: $format")
    else:
        arguments.append("format_in: [TV, TV_SHORT, MOVIE, OVA, ONA]")
    if genre:
        declarations.append("$genre: String")
        arguments.append("genre: $genre")
    if min_popularity:
        declarations.append("$minPopularity: Int")
        arguments.append("popularity_greater: $minPopularity")
    return (
        f"query ({', '.join(declarations)}) {{"
        f" Page(page: 1, perPage: {TOP_SIZE}) {{"
        f" media({', '.join(arguments)}) {{ ...TopFields }} }} }}" + TOP_FRAGMENT
    )


# Animation studios matching a name, best name match first. Producers and publishers are not
# animation studios and have no main-studio shows, so the client drops them.
Q_STUDIO_SEARCH = """
query ($search: String) {
  Page(page: 1, perPage: 25) {
    studios(search: $search, sort: [SEARCH_MATCH]) {
      id
      name
      isAnimationStudio
      favourites
    }
  }
}
"""

# The most favourited studios (producers and publishers included, the client drops them), one
# page of 50. Used for the suggestions /studio shows before anything is typed.
Q_STUDIO_POPULAR = """
query ($page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    studios(sort: [FAVOURITES_DESC]) {
      id
      name
      isAnimationStudio
      favourites
    }
  }
}
"""

# One studio and the 25 shows it is the main studio of, in the order given by $sort (a list of
# MediaSort values, see STUDIO_SORTS). Studio.media takes `isMain`, `sort` and `perPage`.
Q_STUDIO = """
query ($id: Int, $sort: [MediaSort]) {
  Studio(id: $id) {
    id
    name
    siteUrl
    favourites
    media(isMain: true, sort: $sort, perPage: 25) {
      nodes {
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
}
"""

# The orders /studio offers, and the AniList sort each one asks for.
STUDIO_SORTS = {"POPULARITY": "POPULARITY_DESC", "SCORE": "SCORE_DESC", "NEWEST": "START_DATE_DESC"}
# /studio lists these formats, as /season does (specials and music videos would crowd the list).
STUDIO_FORMATS = frozenset({"TV", "TV_SHORT", "MOVIE", "OVA", "ONA"})


# /nsfw's title search: adult-flagged shows, and (a second query, since AniList cannot "or" two
# filters) Ecchi shows that are not adult-flagged.
Q_NSFW_SEARCH_ADULT = """
query ($search: String) {
  Page(page: 1, perPage: 15) {
    media(search: $search, type: ANIME, isAdult: true, sort: SEARCH_MATCH) {
      id
      title { romaji english }
      seasonYear
      format
      genres
      isAdult
    }
  }
}
"""

Q_NSFW_SEARCH_ECCHI = """
query ($search: String) {
  Page(page: 1, perPage: 15) {
    media(search: $search, type: ANIME, genre: "Ecchi", isAdult: false, sort: SEARCH_MATCH) {
      id
      title { romaji english }
      seasonYear
      format
      genres
      isAdult
    }
  }
}
"""

# /nsfw anime's suggestions before anything is typed: the 50 most popular adult-flagged shows and
# the 50 most popular Ecchi shows (the same formats /nsfw recommend picks from).
Q_NSFW_POPULAR_ADULT = """
query {
  Page(page: 1, perPage: 50) {
    media(
      type: ANIME, isAdult: true, format_in: [TV, TV_SHORT, MOVIE, OVA, ONA], sort: POPULARITY_DESC
    ) {
      id
      title { romaji english }
      seasonYear
      format
      isAdult
    }
  }
}
"""

Q_NSFW_POPULAR_ECCHI = """
query {
  Page(page: 1, perPage: 50) {
    media(
      type: ANIME, genre: "Ecchi", isAdult: false, format_in: [TV, TV_SHORT, MOVIE, OVA, ONA],
      sort: POPULARITY_DESC
    ) {
      id
      title { romaji english }
      seasonYear
      format
      isAdult
    }
  }
}
"""

# One show of /nsfw recommend's pool: the $page-th most popular adult-flagged show (or Ecchi show),
# in full, with how many there are in all. A page of one show, so a pick costs one small request.
Q_NSFW_PICK_ADULT = (
    """
query ($page: Int) {
  Page(page: $page, perPage: 1) {
    pageInfo { total }
    media(
      type: ANIME, isAdult: true, format_in: [TV, TV_SHORT, MOVIE, OVA, ONA], sort: POPULARITY_DESC
    ) { ...MediaFields }
  }
}
"""
    + MEDIA_FRAGMENT
)

Q_NSFW_PICK_ECCHI = (
    """
query ($page: Int) {
  Page(page: $page, perPage: 1) {
    pageInfo { total }
    media(
      type: ANIME, genre: "Ecchi", isAdult: false, format_in: [TV, TV_SHORT, MOVIE, OVA, ONA],
      sort: POPULARITY_DESC
    ) { ...MediaFields }
  }
}
"""
    + MEDIA_FRAGMENT
)

# /nsfw studio: one page of 25 of ALL the studio's credits (main or not, since the adult studios
# are mostly credited as producers), asked page by page because Studio.media allows 25 at most
# and the adult and Ecchi shows are picked out of what comes back.
Q_STUDIO_NSFW = Q_STUDIO.replace(
    "query ($id: Int, $sort: [MediaSort])", "query ($id: Int, $sort: [MediaSort], $page: Int)"
).replace(
    "media(isMain: true, sort: $sort, perPage: 25) {\n      nodes {",
    "media(sort: $sort, page: $page, perPage: 25) {\n      pageInfo { hasNextPage }\n      nodes {",
)
assert "$page" in Q_STUDIO_NSFW and "isMain" not in Q_STUDIO_NSFW  # the replacements applied
NSFW_STUDIO_PAGES = 4  # pages of 25 credits read for /nsfw studio (100 shows at most)

# /nsfw: the kinds of show, the size of the pool a random pick is drawn from, and the fans a show
# needs to be ranked by score (adult shows have far fewer than the ones /top ranks).
NSFW_KINDS = ("HENTAI", "ECCHI")
NSFW_POOL_LIMIT = 1000
NSFW_MIN_POPULARITY = 1000


def is_nsfw_media(media: Json) -> bool:
    """Adult-flagged, or an Ecchi show: what /nsfw is for."""
    return bool(media.get("isAdult")) or "Ecchi" in (media.get("genres") or [])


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


def order_shows(shows: list[Json], sort: str) -> list[Json]:
    """Shows best first by POPULARITY, SCORE (unscored last) or NEWEST (undated last).

    Equal values keep their order, and score ties go to the more popular show.
    """

    def popularity(show: Json) -> int:
        return show.get("popularity") or 0

    if sort == "SCORE":
        return sorted(shows, key=lambda s: (-(s.get("averageScore") or 0), -popularity(s)))
    if sort == "NEWEST":

        def newest(show: Json) -> tuple[int, int, int, int]:
            date = show.get("startDate") or {}
            year = date.get("year") or 0  # no date: year 0, which sorts after every real year
            # a show with a year but no month sorts as the last month of that year
            month = date.get("month") or (12 if year else 0)
            return (-year, -month, -(date.get("day") or 0), -popularity(show))

        return sorted(shows, key=newest)
    return sorted(shows, key=lambda s: -popularity(s))


def order_top(shows: list[Json], sort: str) -> list[Json]:
    """Shows best first by SCORE, POPULARITY or TRENDING; ties go to the more popular show."""

    def popularity(show: Json) -> int:
        return show.get("popularity") or 0

    if sort == "SCORE":
        return sorted(shows, key=lambda s: (-(s.get("averageScore") or 0), -popularity(s)))
    if sort == "TRENDING":
        return sorted(shows, key=lambda s: (-(s.get("trending") or 0), -popularity(s)))
    return sorted(shows, key=lambda s: -popularity(s))


def _is_animation_studio(studio: Json, *, producers: bool = False) -> bool:
    """True for a studio with an id and a name that is not marked as a producer or publisher
    (unless `producers`, then any company with an id and a name)."""
    return (
        isinstance(studio.get("id"), int)
        and not isinstance(studio["id"], bool)
        and isinstance(studio.get("name"), str)
        and bool(studio["name"].strip())
        and (producers or studio.get("isAnimationStudio") is not False)
    )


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

    async def get_by_id(self, media_id: int, *, allow_adult: bool = False) -> Json:
        """One anime in full. Adult-flagged ones count as not found unless `allow_adult`."""
        data = await self.query(Q_MEDIA_BY_ID, {"id": media_id}, ttl=3600)
        return self._require_media(data, allow_adult=allow_adult)

    @staticmethod
    def _require_media(data: Json, *, allow_adult: bool = False) -> Json:
        media = data.get("Media")
        if not media or (media.get("isAdult") and not allow_adult):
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

    async def airing_for(
        self, ids: list[int], start: int, end: int, *, max_pages: int = 4
    ) -> tuple[list[Json], bool]:
        """Episodes of the given shows that aired in (start, end) as unix seconds.

        Returns (entries, was_cut_off). One request normally (50 episodes a page). Low priority, so
        the background check never takes the budget the commands need; when the budget is short it
        raises AniListRateLimited and the caller simply tries again next time.
        """
        wanted = sorted({i for i in ids if isinstance(i, int) and not isinstance(i, bool)})
        if not wanted:
            return [], False
        entries: list[Json] = []
        for page in range(1, max_pages + 1):
            data = await self.query(
                Q_AIRING_FOR,
                # AniList's _greater / _lesser are exclusive, so widen the start by one second.
                {"ids": wanted, "start": start - 1, "end": end, "page": page},
                ttl=60,
                low_priority=True,
            )
            block = data.get("Page") or {}
            for item in block.get("airingSchedules") or []:
                media = (item or {}).get("media")
                if (
                    isinstance(media, dict)
                    and isinstance(item.get("episode"), int)
                    and isinstance(item.get("airingAt"), int)
                ):
                    entries.append(item)
            if not (block.get("pageInfo") or {}).get("hasNextPage"):
                return entries, False
        return entries, True

    async def season(self, season: str, year: int) -> list[Json]:
        """The shows of one season (up to 50, most popular first). Adult titles are left out."""
        data = await self.query(Q_SEASON, {"season": season, "year": year}, ttl=3600)
        return [m for m in _page_items(data, "media") if not m.get("isAdult")]

    async def get_media_by_ids(
        self, ids: list[int], *, allow_adult: bool = False
    ) -> dict[int, Json]:
        """Up to 50 shows by id, as {id: media}. Unknown ones are simply missing, and so are
        adult-flagged ones unless `allow_adult`."""
        wanted = sorted({i for i in ids if isinstance(i, int) and not isinstance(i, bool)})[:50]
        if not wanted:
            return {}
        data = await self.query(Q_MEDIA_BY_IDS, {"ids": wanted}, ttl=3600)
        return {
            m["id"]: m
            for m in _page_items(data, "media")
            if isinstance(m.get("id"), int) and (allow_adult or not m.get("isAdult"))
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

    async def search_studios(self, search: str, *, producers: bool = False) -> list[Json]:
        """Up to 25 studios matching a name, best match first.

        Only animation studios, unless `producers` (/nsfw studio: companies such as Pink Pineapple
        are often filed as producers on AniList but are what people look for).
        """
        data = await self.query(Q_STUDIO_SEARCH, {"search": search}, ttl=3600)
        return [
            s for s in _page_items(data, "studios") if _is_animation_studio(s, producers=producers)
        ]

    async def popular_studios(self, page: int) -> tuple[list[Json], bool]:
        """One page (50 at most) of the most favourited animation studios, and whether more follow.

        Low priority: suggestions are a nice extra, so they must not use up the budget that the
        commands themselves need.
        """
        data = await self.query(Q_STUDIO_POPULAR, {"page": page}, ttl=3600, low_priority=True)
        block = data.get("Page") or {}
        studios = [s for s in _page_items(data, "studios") if _is_animation_studio(s)]
        return studios, bool((block.get("pageInfo") or {}).get("hasNextPage"))

    async def get_studio(
        self, studio_id: int, sort: str = "POPULARITY", *, adult: bool = False
    ) -> Json:
        """A studio and the shows it is the main studio of, as `{"id", "name", "siteUrl",
        "favourites", "shows"}`.

        `shows` holds at most 25 TV, TV Short, movie, OVA and ONA shows (adult-only ones removed),
        the top of the whole list in the order `sort` names (POPULARITY, SCORE or NEWEST). AniList
        is asked for them in that order and they are sorted again here, so the order never depends
        on how AniList treats shows with no score or no date. Raises AniListNotFound for a studio
        AniList does not know.

        With `adult` it is the other way round (/nsfw studio): only adult-flagged and Ecchi shows
        are kept, from ALL the studio's credits (main or not). They are read 25 at a time, in the
        order `sort` names, until 25 fit or NSFW_STUDIO_PAGES pages are read.
        """
        order = STUDIO_SORTS.get(sort, STUDIO_SORTS["POPULARITY"])
        studio: Optional[Json] = None
        shows: list[Json] = []
        seen: set[int] = set()
        for page in range(1, (NSFW_STUDIO_PAGES if adult else 1) + 1):
            variables: Json = {"id": studio_id, "sort": [order]}
            if adult:
                variables["page"] = page
            data = await self.query(Q_STUDIO_NSFW if adult else Q_STUDIO, variables, ttl=3600)
            found = data.get("Studio")
            if not isinstance(found, dict) or not isinstance(found.get("id"), int):
                raise AniListNotFound("No matching studio")
            studio = found
            block = found.get("media") or {}
            for node in block.get("nodes") or []:
                if (
                    isinstance(node, dict)
                    and isinstance(node.get("id"), int)
                    and node["id"] not in seen
                    and (is_nsfw_media(node) if adult else not node.get("isAdult"))
                    and node.get("format") in STUDIO_FORMATS
                ):
                    seen.add(node["id"])
                    shows.append(node)
            more = (block.get("pageInfo") or {}).get("hasNextPage") is True
            if not adult or not more or len(shows) >= 25:
                break
        if studio is None:  # cannot happen (the first page raises), kept for the type checker
            raise AniListNotFound("No matching studio")
        return {
            "id": studio["id"],
            "name": studio.get("name") or "Unknown studio",
            "siteUrl": studio.get("siteUrl"),
            "favourites": studio.get("favourites"),
            "shows": order_shows(shows, sort)[:25],
        }

    async def top(
        self, sort: str = "SCORE", *, genre: Optional[str] = None, format: Optional[str] = None
    ) -> list[Json]:
        """The top 10 anime by SCORE, POPULARITY or TRENDING, optionally of one genre and format.

        An unknown order means SCORE. By score, shows that few people list are left out (see
        TOP_MIN_POPULARITY). Adult-only shows are dropped, and the order is applied again here
        so it never depends on how AniList treats shows with no score.
        """
        sort = sort if sort in TOP_SORTS else "SCORE"
        variables: Json = {"sort": [TOP_SORTS[sort]]}
        if genre:
            variables["genre"] = genre
        if format in TOP_FORMATS:
            variables["format"] = format
        if sort == "SCORE":
            variables["minPopularity"] = TOP_MIN_POPULARITY
        query = build_top_query(
            genre="genre" in variables,
            format="format" in variables,
            min_popularity="minPopularity" in variables,
        )
        data = await self.query(query, variables, ttl=3600)
        shows = [
            m
            for m in _page_items(data, "media")
            if isinstance(m.get("id"), int)
            and not isinstance(m["id"], bool)
            and not m.get("isAdult")
        ]
        return order_top(shows, sort)[:TOP_SIZE]

    async def nsfw_autocomplete(self, search: str) -> list[Json]:
        """Up to 25 adult-flagged or Ecchi shows matching a title, best matches first.

        Two requests (adult-flagged, then Ecchi), low priority like every suggestion box.
        """
        found: list[Json] = []
        seen: set[int] = set()
        for query in (Q_NSFW_SEARCH_ADULT, Q_NSFW_SEARCH_ECCHI):
            data = await self.query(query, {"search": search}, ttl=600, low_priority=True)
            for media in _page_items(data, "media"):
                media_id = media.get("id")
                if isinstance(media_id, int) and not isinstance(media_id, bool):
                    if media_id not in seen:
                        seen.add(media_id)
                        found.append(media)
        return found[:25]

    async def nsfw_popular(self) -> list[Json]:
        """The most popular adult-flagged shows and Ecchi shows (50 of each, as title, year and
        id), for the suggestion box before anything is typed.

        Two requests, low priority like every suggestion box, kept by the client for an hour.
        """
        found: list[Json] = []
        seen: set[int] = set()
        for query, adult in ((Q_NSFW_POPULAR_ADULT, True), (Q_NSFW_POPULAR_ECCHI, False)):
            data = await self.query(query, {}, ttl=3600, low_priority=True)
            for media in _page_items(data, "media"):
                media_id = media.get("id")
                if (
                    isinstance(media_id, int)
                    and not isinstance(media_id, bool)
                    and media_id not in seen
                    and bool(media.get("isAdult")) == adult
                ):
                    seen.add(media_id)
                    found.append(media)
        return found

    async def nsfw_top(self, sort: str = "SCORE", content: str = "BOTH") -> list[Json]:
        """The top 10 adult-flagged and/or Ecchi shows by SCORE, POPULARITY or TRENDING.

        `content` is HENTAI, ECCHI or BOTH (an unknown word means BOTH). By score a show needs
        NSFW_MIN_POPULARITY fans. With both kinds each is asked for its own top 10 and the two are
        merged, so the result is the real top 10 of the two together.
        """
        sort = sort if sort in TOP_SORTS else "SCORE"
        kinds = NSFW_KINDS if content not in NSFW_KINDS else (content,)
        merged: list[Json] = []
        seen: set[int] = set()
        for kind in kinds:
            variables: Json = {"sort": [TOP_SORTS[sort]]}
            if kind == "ECCHI":
                variables["genre"] = "Ecchi"
            if sort == "SCORE":
                variables["minPopularity"] = NSFW_MIN_POPULARITY
            query = build_top_query(
                genre=kind == "ECCHI",
                format=False,
                min_popularity="minPopularity" in variables,
                adult=kind == "HENTAI",
            )
            data = await self.query(query, variables, ttl=3600)
            for media in _page_items(data, "media"):
                media_id = media.get("id")
                if (
                    isinstance(media_id, int)
                    and not isinstance(media_id, bool)
                    and media_id not in seen
                    and bool(media.get("isAdult")) == (kind == "HENTAI")
                ):
                    seen.add(media_id)
                    merged.append(media)
        return order_top(merged, sort)[:TOP_SIZE]

    async def nsfw_pick_at(self, kind: str, index: int) -> tuple[Optional[Json], int]:
        """The show at place `index` (0 is the most popular) of one kind's pool, in full, and
        the number of shows of that kind in all (0 if AniList did not say)."""
        query = Q_NSFW_PICK_ECCHI if kind == "ECCHI" else Q_NSFW_PICK_ADULT
        data = await self.query(query, {"page": max(0, index) + 1}, ttl=3600)
        block = data.get("Page") or {}
        total = (block.get("pageInfo") or {}).get("total")
        items = [m for m in _page_items(data, "media") if isinstance(m.get("id"), int)]
        return (items[0] if items else None), (total if isinstance(total, int) else 0)

    async def popular_characters(self, page: int) -> list[Json]:
        """One page (50 at most) of the most favourited characters. Adult-only ones are left out."""
        data = await self.query(Q_CHARACTER_POPULAR, {"page": page}, ttl=3600)
        return [c for c in _page_items(data, "characters") if _has_open_anime_role(c)]

    async def character_page(self, page: int) -> tuple[list[Json], bool]:
        """One page of the most favourited characters (adult-only ones removed) and whether more
        follow. Low priority and not cached: it is for the background list, not for a command."""
        data = await self.query(Q_CHARACTER_POPULAR, {"page": page}, ttl=1, low_priority=True)
        block = data.get("Page") or {}
        characters = [c for c in _page_items(data, "characters") if _has_open_anime_role(c)]
        return characters, bool((block.get("pageInfo") or {}).get("hasNextPage"))

    async def popular_media(self, page: int) -> list[Json]:
        data = await self.query(Q_POPULAR, {"page": page}, ttl=3600)
        return _page_items(data, "media")

    async def catalog_page(self, page: int) -> tuple[list[Json], bool]:
        """One catalog page (50 titles) and whether more follow. Low priority, not cached."""
        data = await self.query(Q_CATALOG, {"page": page}, ttl=1, low_priority=True)
        block = data.get("Page") or {}
        return _page_items(data, "media"), bool((block.get("pageInfo") or {}).get("hasNextPage"))

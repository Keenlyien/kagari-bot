"""A local, searchable list of the ~5,000 most popular anime.

Why it exists: AniList's `search:` only matches whole words ("frieren" finds Frieren, "friere"
finds nothing), so title suggestions as you type cannot come from AniList. Instead the bot keeps
its own list, built slowly in the background, saved to disk, and matches titles itself. That also
makes suggestions instant, spends no AniList requests, and gives /recommend a big, flat pool to
pick from at random.

Everything here is free: it only uses AniList's public API, politely (about 10 requests a minute
for a few minutes once a week), and one small JSON file.
"""

import asyncio
import json
import logging
import math
import os
import random
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from difflib import get_close_matches
from pathlib import Path
from typing import Any, Optional

from kagari.anilist import AniListClient, AniListError, AniListRateLimited, AniListUnavailable

log = logging.getLogger(__name__)

FILE_VERSION = 1
MAX_PAGES = 100  # 50 per page: the top ~5,000 by popularity
PAGE_PAUSE = 6.0  # seconds between pages, so about 10 requests a minute
REFRESH_AFTER = 7 * 86400  # rebuild the list once a week
RESUME_WINDOW = 86400  # an unfinished build is continued if it is under a day old
SAVE_EVERY = 5  # pages
RANDOM_READY_AT = 1000  # entries needed before /recommend picks from the catalog
RECOMMEND_FORMATS = frozenset({"TV", "MOVIE", "OVA", "ONA"})
POPULAR_POOL = 500  # an empty title box suggests random picks from this many of the most popular
FUZZY_CUTOFF = 0.8  # how alike a typed word and a title word must be (0-1)
SHORT_FUZZY_CUTOFF = 0.75  # a little looser up to 5 letters, where one slip costs more
MIN_TOKEN_FOR_FUZZY = 3  # shorter words must match the start of a word exactly
MIN_PARTIAL_WORDS = 3  # words of 3+ letters needed before "most of the words" is a good guess
MAX_RATE_LIMIT_WAITS = 10
UNAVAILABLE_RETRIES = 3
UNAVAILABLE_WAIT = 30.0
RETRY_AFTER_FAILURE = 15 * 60
RECHECK_EVERY = 6 * 3600


def normalize(text: str) -> str:
    """Lower-case, no accents, punctuation as single spaces: "Steins;Gate" -> "steins gate"."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    letters = "".join(c if c.isalnum() else " " for c in plain.casefold())
    return " ".join(letters.split())


@dataclass(frozen=True)
class Entry:
    id: int
    romaji: Optional[str]
    english: Optional[str]
    synonyms: tuple[str, ...]
    year: Optional[int]
    format: Optional[str]
    genres: tuple[str, ...]
    score: Optional[int]  # AniList's 0-100 average
    episodes: Optional[int]

    @classmethod
    def from_media(cls, media: Any) -> Optional["Entry"]:
        """Build an entry from an AniList media dict; None if it is unusable."""
        if not isinstance(media, dict) or _number(media.get("id")) is None:
            return None
        title = media.get("title") if isinstance(media.get("title"), dict) else {}
        romaji, english = _text(title.get("romaji")), _text(title.get("english"))
        if not (romaji or english):
            return None
        return cls(
            id=media["id"],
            romaji=romaji,
            english=english,
            synonyms=tuple(t for t in map(_text, media.get("synonyms") or []) if t),
            year=_number(media.get("seasonYear")),
            format=_text(media.get("format")),
            genres=tuple(g for g in map(_text, media.get("genres") or []) if g),
            score=_number(media.get("averageScore")),
            episodes=_number(media.get("episodes")),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "i": self.id,
            "r": self.romaji,
            "e": self.english,
            "s": list(self.synonyms),
            "y": self.year,
            "f": self.format,
            "g": list(self.genres),
            "a": self.score,
            "n": self.episodes,
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "Entry":
        return cls(
            id=int(raw["i"]),
            romaji=raw["r"],
            english=raw["e"],
            synonyms=tuple(raw["s"]),
            year=raw["y"],
            format=raw["f"],
            genres=tuple(raw["g"]),
            score=raw["a"],
            episodes=raw["n"],
        )

    def as_media(self) -> dict[str, Any]:
        """The same shape AniList's autocomplete query returns, so one code path shows both."""
        return {
            "id": self.id,
            "title": {"romaji": self.romaji, "english": self.english},
            "seasonYear": self.year,
            "format": self.format,
        }

    def all_titles(self) -> list[str]:
        return [t for t in (self.romaji, self.english, *self.synonyms) if t]


def _text(value: Any) -> Optional[str]:
    return value.strip() or None if isinstance(value, str) else None


def _number(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class Catalog:
    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        clock: Callable[[], float] = time.time,
        rng: Optional[random.Random] = None,
    ):
        self.path = path
        self._clock = clock
        self._rng = rng or random.Random()
        self._entries: list[Entry] = []  # most popular first
        self._blobs: list[str] = []  # per entry: "|name|name|..." (normalized)
        self._compact: list[str] = []  # per entry: the same without spaces
        self._words: Optional[dict[str, list[int]]] = None  # word -> entry positions (lazy)
        self._prefixes: dict[int, dict[str, list[str]]] = {}  # length -> prefix -> words (lazy)
        self.complete = False
        self.built_at = 0.0  # when the current (or last) build started
        self.next_page = 1  # where an unfinished build continues
        self._building = asyncio.Lock()

    # ---------------------------------------------------------------- state

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def size(self) -> int:
        return len(self._entries)

    @property
    def ready_for_random(self) -> bool:
        """Big enough that a random pick is really random and not just "the top few"."""
        return self.complete or self.size >= RANDOM_READY_AT

    def needs_build(self) -> bool:
        stale = self._clock() - self.built_at >= REFRESH_AFTER
        return not self._entries or not self.complete or stale

    def _set_entries(self, entries: Iterable[Entry]) -> None:
        self._entries = list(entries)
        names = []
        for entry in self._entries:
            seen: list[str] = []
            for title in entry.all_titles():
                norm = normalize(title)
                if norm and norm not in seen:
                    seen.append(norm)
            names.append(seen)
        self._blobs = ["|" + "|".join(n) for n in names]
        self._compact = ["|" + "|".join(x.replace(" ", "") for x in n) for n in names]
        self._words = None
        self._prefixes = {}

    # ---------------------------------------------------------------- disk

    def load(self) -> bool:
        """Read the saved list. False (catalog stays empty) if there is none or it is unreadable."""
        if self.path is None or not self.path.exists():
            return False
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if raw["version"] != FILE_VERSION:
                raise ValueError(f"unknown file version {raw['version']!r}")
            entries = [Entry.from_json(item) for item in raw["entries"]]
            built_at, complete, next_page = (
                float(raw["built_at"]),
                bool(raw["complete"]),
                int(raw["next_page"]),
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log.warning(
                "Ignoring the saved title list %s (%s); it will be rebuilt.", self.path, exc
            )
            return False
        self._set_entries(entries)
        self.built_at, self.complete, self.next_page = built_at, complete, max(1, next_page)
        log.info(
            "Loaded %d titles from %s (%s)",
            len(entries),
            self.path.name,
            "complete" if complete else "unfinished",
        )
        return True

    def save(self) -> bool:
        if self.path is None:
            return False
        payload = {
            "version": FILE_VERSION,
            "built_at": self.built_at,
            "complete": self.complete,
            "next_page": self.next_page,
            "entries": [e.to_json() for e in self._entries],
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "utf-8")
            os.replace(tmp, self.path)  # a crash mid-write never leaves a half-written list
        except OSError as exc:
            log.warning("Could not save the title list to %s: %s", self.path, exc)
            return False
        return True

    # ---------------------------------------------------------------- building

    def _publish(self, entries: Iterable[Entry], *, complete: bool, next_page: int, started: float):
        self._set_entries(entries)
        self.complete, self.next_page, self.built_at = complete, next_page, started
        self.save()

    async def build(
        self,
        client: AniListClient,
        *,
        sleep: Callable[[float], Any] = asyncio.sleep,
        pause: float = PAGE_PAUSE,
    ) -> bool:
        """Download the list page by page. True when finished, False if it had to stop early.

        An unfinished build keeps what it has and is continued next time. A rebuild of a finished
        list keeps serving the old one until the new one is complete.
        """
        if self._building.locked():
            return False
        async with self._building:
            now = self._clock()
            resuming = (
                not self.complete and bool(self._entries) and now - self.built_at < RESUME_WINDOW
            )
            refreshing = self.complete and bool(self._entries)
            collected: dict[int, Entry] = {e.id: e for e in self._entries} if resuming else {}
            page = self.next_page if resuming else 1
            started = self.built_at if resuming else now

            waits = failures = 0
            finished = False
            while page <= MAX_PAGES:
                try:
                    items, has_next = await client.catalog_page(page)
                except AniListRateLimited as exc:
                    waits += 1
                    if waits > MAX_RATE_LIMIT_WAITS:
                        log.warning("Title list build stopped: AniList keeps rate limiting us.")
                        break
                    await sleep(max(1, exc.retry_after or 1))
                    continue
                except AniListUnavailable as exc:
                    failures += 1
                    if failures >= UNAVAILABLE_RETRIES:
                        log.warning("Title list build stopped: %s", exc)
                        break
                    await sleep(UNAVAILABLE_WAIT)
                    continue
                except AniListError as exc:
                    # Past ~20 pages, AniList refusing a page most likely means "that's all it
                    # will give". Earlier than that it is a real problem worth reporting.
                    if page > 20:
                        log.info("AniList stopped serving pages at %d (%s).", page, exc)
                        finished = True
                    else:
                        log.warning("Title list build stopped on page %d: %s", page, exc)
                    break
                waits = failures = 0

                for media in items:
                    entry = Entry.from_media(media)
                    if entry is not None and entry.id not in collected:
                        collected[entry.id] = entry
                page += 1
                if not has_next:
                    finished = True
                    break
                if not refreshing and (page - 1) % SAVE_EVERY == 0:
                    self._publish(
                        collected.values(), complete=False, next_page=page, started=started
                    )
                await sleep(pause)
            else:
                finished = True  # reached MAX_PAGES

            if finished and collected:
                self._publish(collected.values(), complete=True, next_page=1, started=started)
                log.info("Title list ready: %d titles.", len(collected))
                return True
            if collected and not refreshing:
                self._publish(collected.values(), complete=False, next_page=page, started=started)
            return False

    async def maintain(
        self,
        client: AniListClient,
        *,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        """Keep the list built and fresh for as long as the bot runs."""
        while True:
            ok = True
            if self.needs_build():
                ok = await self.build(client, sleep=sleep)
            await sleep(RECHECK_EVERY if ok else RETRY_AFTER_FAILURE)

    # ---------------------------------------------------------------- searching

    def search(self, text: str, limit: int = 10) -> list[Entry]:
        """Titles that match what was typed so far, best first (ties go to the more popular)."""
        query = normalize(text)
        if len(query) < 2 or not self._entries:
            return []
        compact = query.replace(" ", "")
        tokens = query.split()
        hits: list[tuple[int, int]] = []
        for i, blob in enumerate(self._blobs):
            if "|" + query in blob:
                tier = 0  # a title starts with it
            elif " " + query in blob:
                tier = 1  # a word in a title starts with it ("friere" -> "Sousou no Frieren")
            elif len(tokens) > 1 and all(("|" + t in blob or " " + t in blob) for t in tokens):
                tier = 2  # every word typed starts some word, in any order
            elif len(compact) >= 4 and compact in self._compact[i]:
                tier = 3  # "steinsgate" -> "Steins;Gate"
            else:
                continue
            hits.append((tier, i))
        if hits:
            hits.sort()
            return [self._entries[i] for _, i in hits[:limit]]
        return self._fuzzy(tokens, limit) or self._partial(tokens, limit)

    def _vocabulary(self) -> dict[str, list[int]]:
        if self._words is None:
            words: dict[str, list[int]] = {}
            for i, blob in enumerate(self._blobs):
                for word in set(blob.replace("|", " ").split()):
                    words.setdefault(word, []).append(i)
            self._words = words
        return self._words

    def _prefix_table(self, length: int) -> dict[str, list[str]]:
        table = self._prefixes.get(length)
        if table is None:
            table = {}
            for word in self._vocabulary():
                table.setdefault(word[:length], []).append(word)
            self._prefixes[length] = table
        return table

    def _fuzzy(self, tokens: list[str], limit: int) -> list[Entry]:
        """Typos: 'freiren' -> Frieren. Only used when nothing matched exactly."""
        if not tokens:
            return []
        words = self._vocabulary()
        candidates: Optional[set[int]] = None
        for token in tokens:
            if len(token) < MIN_TOKEN_FOR_FUZZY:  # "on", "no": too short to guess at
                found = {i for w, idx in words.items() if w.startswith(token) for i in idx}
            else:
                table = self._prefix_table(len(token))
                cutoff = SHORT_FUZZY_CUTOFF if len(token) <= 5 else FUZZY_CUTOFF
                close = get_close_matches(token, list(table), n=8, cutoff=cutoff)
                found = {i for prefix in close for w in table[prefix] for i in words[w]}
            candidates = found if candidates is None else candidates & found
            if not candidates:
                return []
        return [self._entries[i] for i in sorted(candidates or ())[:limit]]

    def _partial(self, tokens: list[str], limit: int) -> list[Entry]:
        """A long text that is not quite a title: the shows sharing most of its words.

        "That time I got reincarnated as the 7th prince" is no title, yet it shares "reincarnated",
        "the", "7th" and "prince" with one. Words of under 3 letters are ignored, a title needs at
        least half of the remaining words (and 2), and a rare word counts for more than a common
        one ("7th" over "the"). Only used when nothing matched better.
        """
        words = [t for t in dict.fromkeys(tokens) if len(t) >= MIN_TOKEN_FOR_FUZZY]
        if len(words) < MIN_PARTIAL_WORDS:
            return []
        need = max(2, (len(words) + 1) // 2)
        total = len(self._blobs)
        matched = [0] * total
        score = [0.0] * total
        for word in words:
            starts = ("|" + word, " " + word)
            having = [i for i, blob in enumerate(self._blobs) if any(m in blob for m in starts)]
            weight = math.log(total / len(having)) if having else 0.0
            for i in having:
                matched[i] += 1
                score[i] += weight
        best = [i for i in range(total) if matched[i] >= need]
        best.sort(key=lambda i: (-score[i], i))
        return [self._entries[i] for i in best[:limit]]

    # ---------------------------------------------------------------- random picks

    def popular(self, count: int, *, among: int = POPULAR_POOL) -> list[Entry]:
        """`count` different titles chosen at random from the `among` most popular ones (fewer if
        the list is smaller). It is what a title box suggests before anything is typed."""
        pool = self._entries[:among]
        return self._rng.sample(pool, min(count, len(pool)))

    def matching(
        self,
        *,
        genre: Optional[str] = None,
        min_score: Optional[int] = None,
        max_episodes: Optional[int] = None,
    ) -> list[Entry]:
        """Everything /recommend may pick for these filters (score is on a 1-10 scale)."""
        return [
            e
            for e in self._entries
            if e.format in RECOMMEND_FORMATS
            and (genre is None or genre in e.genres)
            and (not min_score or (e.score is not None and e.score >= min_score * 10))
            and (not max_episodes or (e.episodes is not None and e.episodes <= max_episodes))
        ]

    def comparable(self, metric: str) -> list[Entry]:
        """Everything /higher-lower may use: a number to compare ("score" or "episodes"), at
        least 1, for shows of the formats /recommend picks from."""
        wanted = {"score": lambda e: e.score, "episodes": lambda e: e.episodes}.get(metric)
        if wanted is None:
            raise ValueError(f"unknown metric {metric!r}")
        return [e for e in self._entries if e.format in RECOMMEND_FORMATS and (wanted(e) or 0) >= 1]

    def pick(
        self,
        *,
        genre: Optional[str] = None,
        min_score: Optional[int] = None,
        max_episodes: Optional[int] = None,
        exclude: Iterable[int] = (),
    ) -> tuple[Optional[Entry], int]:
        """One entry chosen uniformly at random, and how many matched. (None, 0) if none did."""
        skip = set(exclude)
        pool = self.matching(genre=genre, min_score=min_score, max_episodes=max_episodes)
        remaining = [e for e in pool if e.id not in skip]
        return (self._rng.choice(remaining) if remaining else None), len(pool)

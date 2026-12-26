"""A local list of the ~5,000 most favourited anime characters, for /random-char and friends.

/random-char used to roll from the 1,000 most popular characters, so it always showed the same
crowd. Now the bot keeps the ids and names of the top 5,000 (built slowly in the background, like
the title list, and saved to one small JSON file) and every /random-char command draws its own
random 1,000 from them. Drawing costs no AniList request; only showing a character does.
/guess-character takes its wrong answers from the saved names, so they cost no request either.

Everything here is free: public AniList only, about 10 requests a minute for ten minutes a week.
"""

import asyncio
import json
import logging
import os
import random
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from kagari.anilist import AniListClient, AniListError, AniListRateLimited, AniListUnavailable
from kagari.catalog import normalize

log = logging.getLogger(__name__)

FILE_VERSION = 2  # version 1 held ids only; it is still read, then rebuilt to add the names
MAX_PAGES = 100  # 50 per page: the top ~5,000 by favourites
DECK_SIZE = 1000  # characters one /random-char command rolls from
MIN_GUESS_NAMES = 50  # names needed before /guess-character can offer wrong answers
PAGE_PAUSE = 6.0  # seconds between pages, so about 10 requests a minute
REFRESH_AFTER = 7 * 86400
RESUME_WINDOW = 86400  # an unfinished build is continued if it is under a day old
SAVE_EVERY = 5  # pages
MAX_RATE_LIMIT_WAITS = 10
UNAVAILABLE_RETRIES = 3
UNAVAILABLE_WAIT = 30.0
RETRY_AFTER_FAILURE = 15 * 60
RECHECK_EVERY = 6 * 3600
POPULAR_AMONG = 300  # an empty /character box suggests random picks from this many of the top
MIN_SEARCH_CHARS = 2  # letters typed before the saved names are searched


class CharacterPool:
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
        self.ids: list[int] = []  # most favourited first
        self.names: dict[int, str] = {}  # id -> full name, for the ids that have one
        self.complete = False
        self.built_at = 0.0  # when the current (or last) build started
        self.next_page = 1  # where an unfinished build continues
        self._building = asyncio.Lock()
        self._rows: Optional[list[tuple[int, str, str]]] = None  # (id, name, normalized name)

    def __len__(self) -> int:
        return len(self.ids)

    @property
    def ready(self) -> bool:
        """Finished and big enough that a draw is really random and not just "the top few"."""
        return self.complete and len(self.ids) >= DECK_SIZE

    @property
    def guessable(self) -> bool:
        """Ready, and with enough names to offer wrong answers (an old file has none yet)."""
        return self.ready and len(self.names) >= MIN_GUESS_NAMES

    def needs_build(self) -> bool:
        stale = self._clock() - self.built_at >= REFRESH_AFTER
        nameless = bool(self.ids) and not self.names  # a version-1 file: rebuild once for the names
        return not self.ids or not self.complete or stale or nameless

    def pick_others(
        self, answer_id: int, count: int = 3, rng: Optional[random.Random] = None
    ) -> list[tuple[int, str]]:
        """`count` other characters (id, name) with different names, for wrong answers."""
        rng = rng or self._rng
        taken = {self.names.get(answer_id, "").casefold()}
        candidates = list(self.names)  # the answer's own name is already in `taken`
        rng.shuffle(candidates)
        chosen: list[tuple[int, str]] = []
        for character_id in candidates:
            name = self.names[character_id]
            if name.casefold() in taken:
                continue
            taken.add(name.casefold())
            chosen.append((character_id, name))
            if len(chosen) == count:
                break
        return chosen

    def _search_rows(self) -> list[tuple[int, str, str]]:
        """Every saved name with its normalized form, most favourited first (made on first use)."""
        if self._rows is None:
            self._rows = [(i, n, normalize(n)) for i, n in self.names.items()]
        return self._rows

    def popular_names(
        self, count: int, *, among: int = POPULAR_AMONG, rng: Optional[random.Random] = None
    ) -> list[tuple[int, str]]:
        """`count` characters (id, name) picked at random from the `among` most favourited ones,
        for the suggestions of an empty /character box."""
        rng = rng or self._rng
        rows = self._search_rows()[:among]
        return [(i, n) for i, n, _ in rng.sample(rows, min(count, len(rows)))]

    def search_names(self, text: str, limit: int = 25) -> list[tuple[int, str]]:
        """Saved characters (id, name) whose name fits what was typed so far, best first.

        A name that starts with the text comes first, then names with a word that starts with it,
        then names where every typed word starts some word. The more favourited come first among
        equals. Nothing is looked up before MIN_SEARCH_CHARS letters are typed.
        """
        query = normalize(text)
        if len(query) < MIN_SEARCH_CHARS:
            return []
        tokens = query.split()
        hits: list[tuple[int, int]] = []
        rows = self._search_rows()
        for position, (_, _, norm) in enumerate(rows):
            padded = " " + norm
            if norm.startswith(query):
                tier = 0
            elif " " + query in padded:
                tier = 1
            elif len(tokens) > 1 and all(" " + t in padded for t in tokens):
                tier = 2
            else:
                continue
            hits.append((tier, position))
        hits.sort()
        return [(rows[position][0], rows[position][1]) for _, position in hits[:limit]]

    def draw(self, size: int = DECK_SIZE, rng: Optional[random.Random] = None) -> list[int]:
        """`size` different ids picked at random (all of them, shuffled, if there are fewer)."""
        rng = rng or self._rng
        return rng.sample(self.ids, min(size, len(self.ids)))

    # ---------------------------------------------------------------- disk

    def load(self) -> bool:
        """Read the saved list. False (the pool stays empty) if there is none or it is unusable."""
        if self.path is None or not self.path.exists():
            return False
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if raw["version"] not in (1, FILE_VERSION):
                raise ValueError(f"unknown file version {raw['version']!r}")
            ids = [int(i) for i in raw["ids"]]
            names = [str(n) for n in raw["names"]] if raw["version"] >= 2 else []
            if names and len(names) != len(ids):
                raise ValueError("names and ids do not match")
            built_at, complete, next_page = (
                float(raw["built_at"]),
                bool(raw["complete"]),
                int(raw["next_page"]),
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log.warning(
                "Ignoring the saved character list %s (%s); it will be rebuilt.", self.path, exc
            )
            return False
        self.ids = list(dict.fromkeys(ids))
        self.names = {i: n for i, n in zip(ids, names, strict=True) if n} if names else {}
        self._rows = None
        self.built_at, self.complete, self.next_page = built_at, complete, max(1, next_page)
        log.info(
            "Loaded %d characters from %s (%s)",
            len(self.ids),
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
            "ids": self.ids,
            "names": [self.names.get(i, "") for i in self.ids],
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self.path)  # a crash mid-write never leaves a half-written list
        except OSError as exc:
            log.warning("Could not save the character list to %s: %s", self.path, exc)
            return False
        return True

    # ---------------------------------------------------------------- building

    def _publish(
        self, found: dict[int, str], *, complete: bool, next_page: int, started: float
    ) -> None:
        self.ids = list(found)
        self.names = {i: n for i, n in found.items() if n}
        self._rows = None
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
            resuming = not self.complete and bool(self.ids) and now - self.built_at < RESUME_WINDOW
            refreshing = self.complete and bool(self.ids)
            collected: dict[int, str] = (
                {i: self.names.get(i, "") for i in self.ids} if resuming else {}
            )
            page = self.next_page if resuming else 1
            started = self.built_at if resuming else now

            waits = failures = 0
            finished = False
            while page <= MAX_PAGES:
                try:
                    characters, has_next = await client.character_page(page)
                except AniListRateLimited as exc:
                    waits += 1
                    if waits > MAX_RATE_LIMIT_WAITS:
                        log.warning("Character list build stopped: AniList keeps rate limiting us.")
                        break
                    await sleep(max(1, exc.retry_after or 1))
                    continue
                except AniListUnavailable as exc:
                    failures += 1
                    if failures >= UNAVAILABLE_RETRIES:
                        log.warning("Character list build stopped: %s", exc)
                        break
                    await sleep(UNAVAILABLE_WAIT)
                    continue
                except AniListError as exc:
                    # Far down the list, a refused page most likely means "that's all it will
                    # give". Earlier than that it is a real problem worth reporting.
                    if page > 20:
                        log.info("AniList stopped serving character pages at %d (%s).", page, exc)
                        finished = True
                    else:
                        log.warning("Character list build stopped on page %d: %s", page, exc)
                    break
                waits = failures = 0

                for character in characters:
                    name = (character.get("name") or {}).get("full") or ""
                    collected.setdefault(character["id"], name)
                page += 1
                if not has_next:
                    finished = True
                    break
                if not refreshing and (page - 1) % SAVE_EVERY == 0:
                    self._publish(collected, complete=False, next_page=page, started=started)
                await sleep(pause)
            else:
                finished = True  # reached MAX_PAGES

            if finished and collected:
                self._publish(collected, complete=True, next_page=1, started=started)
                log.info("Character list ready: %d characters.", len(collected))
                return True
            if collected and not refreshing:
                self._publish(collected, complete=False, next_page=page, started=started)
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

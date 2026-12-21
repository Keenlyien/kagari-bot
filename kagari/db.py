"""The bot's database: one small SQLite file (free, and built into Python).

It holds each Discord user's watchlist and their best game streaks. Every call opens the file,
does one thing in one transaction and closes it again, so there is nothing to start up or shut
down, and a missing file or table is simply created. Calls run in a worker thread so they never
block the bot.
"""

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from kagari.errors import BotUserError

log = logging.getLogger(__name__)

PLANNING = "PLANNING"
WATCHING = "WATCHING"
COMPLETED = "COMPLETED"
STATUSES = (WATCHING, PLANNING, COMPLETED)  # the order lists are shown in
MIN_RATING, MAX_RATING = 1, 10
MAX_ITEMS = 500  # shows per person; stops one person filling the disk

TRIVIA = "trivia"
HIGHER_LOWER = "higher_lower"
GUESS_CHARACTER = "guess_character"
GAMES = (TRIVIA, HIGHER_LOWER, GUESS_CHARACTER)

SCHEMA_VERSION = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlist (
    user_id    INTEGER NOT NULL,
    anime_id   INTEGER NOT NULL,
    title      TEXT    NOT NULL,
    year       INTEGER,
    status     TEXT    NOT NULL CHECK (status IN ('PLANNING', 'WATCHING', 'COMPLETED')),
    rating     INTEGER CHECK (rating IS NULL OR (rating BETWEEN 1 AND 10)),
    added_at   INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, anime_id),
    CHECK (rating IS NULL OR status = 'COMPLETED')
);
CREATE TABLE IF NOT EXISTS game_stats (
    user_id     INTEGER NOT NULL,
    game        TEXT    NOT NULL,
    best_streak INTEGER NOT NULL DEFAULT 0 CHECK (best_streak >= 0),
    correct     INTEGER NOT NULL DEFAULT 0 CHECK (correct >= 0),
    played      INTEGER NOT NULL DEFAULT 0 CHECK (played >= 0),
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (user_id, game)
);
"""
_COLUMNS = "anime_id, title, year, status, rating"


class WatchlistUnavailable(BotUserError):
    """The watchlist file could not be read or written."""

    def __init__(self) -> None:
        super().__init__("I couldn't read or save your watchlist right now. Please try again.")


class StatsUnavailable(BotUserError):
    """The game stats could not be read or written."""

    def __init__(self) -> None:
        super().__init__("I couldn't read or save your game stats right now. Please try again.")


@dataclass(frozen=True)
class GameStats:
    best_streak: int
    correct: int
    played: int


@dataclass(frozen=True)
class WatchItem:
    anime_id: int
    title: str
    year: Optional[int]
    status: str
    rating: Optional[int]


def _item(row: tuple) -> WatchItem:
    return WatchItem(*row)


def sort_key(item: WatchItem) -> tuple[int, str, int]:
    """Watching first, then plan to watch, then completed; each A to Z."""
    return (STATUSES.index(item.status), item.title.casefold(), item.anime_id)


class _SQLiteFile:
    """What the watchlist and the game stats share: one file, one short transaction per call."""

    _unavailable: Callable[[], BotUserError] = WatchlistUnavailable
    _what = "Database"

    def __init__(self, path: Path, clock: Callable[[], float] = time.time, timeout: float = 5.0):
        self.path = Path(path)
        self._clock = clock
        self._timeout = timeout  # seconds to wait if the file is busy

    # ------------------------------------------------------------ plumbing

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=self._timeout)
        try:
            conn.executescript(_SCHEMA)
            if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        except BaseException:
            conn.close()
            raise
        return conn

    def _transaction(self, work: Callable[..., Any], *args: Any) -> Any:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")  # no one else can change the file mid-operation
            result = work(conn, *args)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    async def _run(self, work: Callable[..., Any], *args: Any) -> Any:
        try:
            return await asyncio.to_thread(self._transaction, work, *args)
        except (sqlite3.Error, OSError) as exc:
            log.error("%s error (%s): %s", self._what, self.path, exc)
            raise self._unavailable() from exc


class WatchlistDB(_SQLiteFile):
    _unavailable = WatchlistUnavailable
    _what = "Watchlist database"

    @staticmethod
    def _find(conn: sqlite3.Connection, user_id: int, anime_id: int) -> Optional[WatchItem]:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM watchlist WHERE user_id = ? AND anime_id = ?",
            (user_id, anime_id),
        ).fetchone()
        return _item(row) if row else None

    # ------------------------------------------------------------ operations

    async def items(self, user_id: int, status: Optional[str] = None) -> list[WatchItem]:
        """The person's list, in display order; only one status when `status` is given."""

        def work(conn):
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM watchlist WHERE user_id = ?", (user_id,)
            ).fetchall()
            return [_item(r) for r in rows]

        found = await self._run(work)
        return sorted((i for i in found if status in (None, i.status)), key=sort_key)

    async def get(self, user_id: int, anime_id: int) -> Optional[WatchItem]:
        return await self._run(lambda conn: self._find(conn, user_id, anime_id))

    async def add(
        self, user_id: int, anime_id: int, title: str, year: Optional[int], status: str
    ) -> tuple[str, Optional[WatchItem]]:
        """Add a show.

        Returns ("added", item), ("exists", the item already there) or ("full", None).
        """

        def work(conn):
            existing = self._find(conn, user_id, anime_id)
            if existing:
                return "exists", existing
            count = conn.execute(
                "SELECT COUNT(*) FROM watchlist WHERE user_id = ?", (user_id,)
            ).fetchone()[0]
            if count >= MAX_ITEMS:
                return "full", None
            now = int(self._clock())
            conn.execute(
                "INSERT INTO watchlist (user_id, anime_id, title, year, status, rating, "
                "added_at, updated_at) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
                (user_id, anime_id, title, year, status, now, now),
            )
            return "added", WatchItem(anime_id, title, year, status, None)

        return await self._run(work)

    async def set_status(
        self, user_id: int, anime_id: int, status: str
    ) -> Optional[tuple[WatchItem, WatchItem]]:
        """Change a show's status. Returns (before, after), or None when it is not on the list.

        A rating only belongs to a completed show, so moving it anywhere else clears the rating.
        """

        def work(conn):
            before = self._find(conn, user_id, anime_id)
            if before is None:
                return None
            rating = before.rating if status == COMPLETED else None
            conn.execute(
                "UPDATE watchlist SET status = ?, rating = ?, updated_at = ? "
                "WHERE user_id = ? AND anime_id = ?",
                (status, rating, int(self._clock()), user_id, anime_id),
            )
            return before, WatchItem(anime_id, before.title, before.year, status, rating)

        return await self._run(work)

    async def rate(
        self, user_id: int, anime_id: int, rating: int
    ) -> tuple[str, Optional[WatchItem], Optional[int]]:
        """Rate a completed show. Returns (outcome, item, previous rating).

        The outcome is "rated", "missing" (not on the list) or "not_completed".
        """
        if not MIN_RATING <= rating <= MAX_RATING:
            raise ValueError(f"rating must be {MIN_RATING}-{MAX_RATING}")

        def work(conn):
            item = self._find(conn, user_id, anime_id)
            if item is None:
                return "missing", None, None
            if item.status != COMPLETED:
                return "not_completed", item, None
            conn.execute(
                "UPDATE watchlist SET rating = ?, updated_at = ? "
                "WHERE user_id = ? AND anime_id = ?",
                (rating, int(self._clock()), user_id, anime_id),
            )
            return (
                "rated",
                WatchItem(anime_id, item.title, item.year, item.status, rating),
                item.rating,
            )

        return await self._run(work)

    async def remove(self, user_id: int, anime_id: int) -> Optional[WatchItem]:
        """Delete a show. Returns what was removed, or None when it was not on the list."""

        def work(conn):
            item = self._find(conn, user_id, anime_id)
            if item is not None:
                conn.execute(
                    "DELETE FROM watchlist WHERE user_id = ? AND anime_id = ?", (user_id, anime_id)
                )
            return item

        return await self._run(work)


class StatsDB(_SQLiteFile):
    """Best streaks and totals per person and game (trivia, higher-lower).

    Kept in the same file as the watchlist, so there is still just one file to back up.
    """

    _unavailable = StatsUnavailable
    _what = "Game stats database"

    async def record_round(self, user_id: int, game: str, *, correct: bool, streak: int) -> None:
        """Count one answered round; `streak` is the person's streak after it (0 if wrong)."""
        if game not in GAMES:
            raise ValueError(f"unknown game {game!r}")
        if streak < 0:
            raise ValueError("streak cannot be negative")

        def work(conn):
            conn.execute(
                "INSERT INTO game_stats (user_id, game, best_streak, correct, played, updated_at)"
                " VALUES (?, ?, ?, ?, 1, ?)"
                " ON CONFLICT (user_id, game) DO UPDATE SET"
                " best_streak = MAX(best_streak, excluded.best_streak),"
                " correct = correct + excluded.correct,"
                " played = played + 1,"
                " updated_at = excluded.updated_at",
                (user_id, game, streak, 1 if correct else 0, int(self._clock())),
            )

        await self._run(work)

    async def get(self, user_id: int, game: str) -> Optional[GameStats]:
        """One person's stats for a game, or None if they have never played it."""

        def work(conn):
            row = conn.execute(
                "SELECT best_streak, correct, played FROM game_stats"
                " WHERE user_id = ? AND game = ?",
                (user_id, game),
            ).fetchone()
            return GameStats(*row) if row else None

        return await self._run(work)

    async def top(
        self, game: str, limit: int = 10, min_streak: int = 0
    ) -> list[tuple[int, GameStats]]:
        """The best players of a game as (user id, stats): best streak, then most correct.

        Only people whose best streak is at least `min_streak`.
        """

        def work(conn):
            rows = conn.execute(
                "SELECT user_id, best_streak, correct, played FROM game_stats"
                " WHERE game = ? AND best_streak >= ?"
                " ORDER BY best_streak DESC, correct DESC, user_id ASC LIMIT ?",
                (game, min_streak, max(0, limit)),
            ).fetchall()
            return [(r[0], GameStats(*r[1:])) for r in rows]

        return await self._run(work)

    async def rank(self, user_id: int, game: str, min_streak: int = 1) -> Optional[tuple[int, int]]:
        """(place, number of ranked players) in the order `top` uses, or None if not ranked."""

        def work(conn):
            mine = conn.execute(
                "SELECT best_streak, correct FROM game_stats WHERE user_id = ? AND game = ?",
                (user_id, game),
            ).fetchone()
            if mine is None or mine[0] < min_streak:
                return None
            ahead = conn.execute(
                "SELECT COUNT(*) FROM game_stats WHERE game = ? AND best_streak >= ? AND ("
                " best_streak > ? OR (best_streak = ? AND (correct > ?"
                " OR (correct = ? AND user_id < ?))))",
                (game, min_streak, mine[0], mine[0], mine[1], mine[1], user_id),
            ).fetchone()[0]
            total = conn.execute(
                "SELECT COUNT(*) FROM game_stats WHERE game = ? AND best_streak >= ?",
                (game, min_streak),
            ).fetchone()[0]
            return ahead + 1, total

        return await self._run(work)

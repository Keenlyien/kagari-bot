"""Shared fakes: an HTTP session that answers like AniList, a clock, interactions, sample data."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from kagari.anilist import AniListClient
from kagari.catalog import Catalog
from kagari.characterpool import CharacterPool
from kagari.config import Settings
from kagari.db import StatsDB, WatchlistDB


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None, raw=None):
        self.status = status
        self._payload = payload
        self.headers = headers or {}
        self._raw = raw

    async def json(self, content_type=None):
        if self._raw is not None:
            return json.loads(self._raw)
        return self._payload


class _Context:
    def __init__(self, outcome):
        self.outcome = outcome

    async def __aenter__(self):
        await asyncio.sleep(0)  # a real request lets other tasks run
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Stands in for aiohttp.ClientSession. `handler(query, variables)` returns what AniList would.

    The handler may return a dict (sent as {"data": dict}), a FakeResponse, or an exception
    to raise.
    """

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(json)
        outcome = self.handler(json["query"], json["variables"])
        if isinstance(outcome, dict):
            outcome = FakeResponse(200, {"data": outcome})
        return _Context(outcome)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_media(id=1, **overrides):
    media = {
        "id": id,
        "siteUrl": f"https://anilist.co/anime/{id}",
        "title": {
            "romaji": "Sousou no Frieren",
            "english": "Frieren: Beyond Journey's End",
            "native": "葬送のフリーレン",
        },
        "synonyms": ["Frieren"],
        "description": (
            "After the party of heroes defeated the Demon King, they restored peace.<br>"
            "<br>~!This is a spoiler!~ The mage Frieren outlives her friends and sets out again."
        ),
        "format": "TV",
        "status": "FINISHED",
        "episodes": 28,
        "duration": 24,
        "season": "FALL",
        "seasonYear": 2023,
        "startDate": {"year": 2023, "month": 9, "day": 29},
        "averageScore": 91,
        "popularity": 300000,
        "genres": ["Adventure", "Drama", "Fantasy"],
        "isAdult": False,
        "coverImage": {"large": "https://img.example/cover.jpg", "color": "#e4a15d"},
        "studios": {"nodes": [{"name": "Madhouse"}]},
        "nextAiringEpisode": None,
    }
    media.update(overrides)
    return media


def make_pool(count=50):
    """A page of distinct anime with long descriptions that mention their own titles."""
    pool = []
    for i in range(count):
        name = f"Series Number {i}"
        pool.append(
            {
                "id": 1000 + i,
                "siteUrl": f"https://anilist.co/anime/{1000 + i}",
                "title": {"romaji": f"{name} Romaji", "english": name, "native": f"番組{i}"},
                "synonyms": [],
                "description": (
                    f"The story of {name} follows a young hero who sets out across the kingdom to "
                    f"find a lost relic and save the people. {name} is loved by many viewers."
                ),
                "coverImage": {"large": f"https://img.example/{i}.jpg", "color": "#112233"},
            }
        )
    return pool


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def settings(tmp_path):
    # data_dir inside tmp_path so no test ever writes into the real project folder
    return Settings(token="test-token", timezone=ZoneInfo("Asia/Manila"), data_dir=tmp_path)


def make_client(handler, *, clock=None, max_per_minute=25):
    session = FakeSession(handler)
    clock = clock or FakeClock()
    client = AniListClient(session, max_per_minute=max_per_minute, clock=clock)
    return client, session, clock


def make_bot(
    client, settings, catalog=None, session=None, watchlist=None, stats=None, characters=None
):
    """The few attributes the cogs use from the real bot."""
    return SimpleNamespace(
        anilist=client,
        settings=settings,
        catalog=catalog if catalog is not None else Catalog(),
        characters=characters if characters is not None else CharacterPool(),
        session=session,
        watchlist=watchlist or WatchlistDB(settings.data_dir / "watchlist.db"),
        stats=stats or StatsDB(settings.data_dir / "watchlist.db"),
        get_cog=lambda name: None,
    )


def make_interaction(user_id=42):
    interaction = MagicMock()
    interaction.user.id = user_id
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.followup.send = AsyncMock(return_value=MagicMock(edit=AsyncMock()))
    interaction.edit_original_response = AsyncMock()
    interaction.message = MagicMock()
    return interaction

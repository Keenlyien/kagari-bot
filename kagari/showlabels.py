"""Words and small helpers shared by everything that talks about a person's watchlist."""

import discord

from kagari.db import COMPLETED, PLANNING, WATCHING, WatchItem
from kagari.textutil import truncate

STATUS_NAMES = {PLANNING: "Plan to watch", WATCHING: "Watching", COMPLETED: "Completed"}
STATUS_EMOJI = {PLANNING: "🕒", WATCHING: "▶️", COMPLETED: "✅"}
TITLE_LIMIT = 80  # characters of a title shown in a list line or a message


def safe(text: str, limit: int = TITLE_LIMIT) -> str:
    """Text that can sit inside **bold** in a message without formatting or pinging anyone."""
    return discord.utils.escape_mentions(discord.utils.escape_markdown(truncate(text, limit)))


def named(item: WatchItem) -> str:
    """The show as it is written in messages: **Title** (year)."""
    year = f" ({item.year})" if item.year else ""
    return f"**{safe(item.title)}**{year}"

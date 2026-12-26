"""Settings read from environment variables (and a .env file in development)."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

PLACEHOLDER_TOKEN = "your-discord-bot-token"
VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
# Where the bot keeps its saved title list: a `data` folder next to the `kagari` package.
DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"


class ConfigError(RuntimeError):
    """A setting is missing or invalid. The message is safe to show to whoever runs the bot."""


@dataclass(frozen=True)
class Settings:
    token: str
    timezone: ZoneInfo
    guild_id: Optional[int] = None
    anilist_max_per_minute: int = 25
    log_level: str = "INFO"
    data_dir: Path = DEFAULT_DATA_DIR
    enable_nsfw: bool = False  # load /nsfw (adult and Ecchi shows, age-restricted channels only)


def load_settings(env: Optional[Mapping[str, str]] = None) -> Settings:
    env = os.environ if env is None else env

    token = (env.get("DISCORD_TOKEN") or "").strip()
    if not token or token == PLACEHOLDER_TOKEN:
        raise ConfigError(
            "DISCORD_TOKEN is not set. Copy .env.example to .env and paste your bot token."
        )

    guild_raw = (env.get("GUILD_ID") or "").strip()
    guild_id: Optional[int] = None
    if guild_raw:
        if not (guild_raw.isascii() and guild_raw.isdigit()):
            raise ConfigError(f"GUILD_ID must be a number (your server's ID), got {guild_raw!r}.")
        guild_id = int(guild_raw)

    tz_name = (env.get("TIMEZONE") or "Asia/Tokyo").strip()
    try:
        timezone = ZoneInfo(tz_name)
    except (KeyError, ValueError, OSError) as exc:
        # ZoneInfoNotFoundError is a KeyError subclass.
        raise ConfigError(
            f"TIMEZONE {tz_name!r} is not a valid timezone name (example: Asia/Tokyo)."
        ) from exc

    budget_raw = (env.get("ANILIST_MAX_PER_MINUTE") or "25").strip()
    try:
        budget = int(budget_raw)
    except ValueError as exc:
        raise ConfigError(
            f"ANILIST_MAX_PER_MINUTE must be a whole number, got {budget_raw!r}."
        ) from exc
    if not 1 <= budget <= 90:
        raise ConfigError("ANILIST_MAX_PER_MINUTE must be between 1 and 90.")

    level = (env.get("LOG_LEVEL") or "INFO").strip().upper()
    if level not in VALID_LOG_LEVELS:
        raise ConfigError(
            f"LOG_LEVEL {level!r} is not valid (use DEBUG, INFO, WARNING, ERROR or CRITICAL)."
        )

    data_dir_raw = (env.get("DATA_DIR") or "").strip()
    data_dir = Path(data_dir_raw).expanduser() if data_dir_raw else DEFAULT_DATA_DIR

    nsfw_raw = (env.get("ENABLE_NSFW") or "").strip().lower()
    if nsfw_raw in ("1", "true", "yes", "on"):
        enable_nsfw = True
    elif nsfw_raw in ("", "0", "false", "no", "off"):
        enable_nsfw = False
    else:
        raise ConfigError(f"ENABLE_NSFW must be true or false, got {nsfw_raw!r}.")

    return Settings(
        token=token,
        timezone=timezone,
        guild_id=guild_id,
        anilist_max_per_minute=budget,
        log_level=level,
        data_dir=data_dir,
        enable_nsfw=enable_nsfw,
    )

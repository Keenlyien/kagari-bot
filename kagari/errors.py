"""Turning exceptions into messages that are safe and useful to show in Discord."""

from typing import Optional

from kagari.anilist import (
    AniListError,
    AniListNotFound,
    AniListRateLimited,
    AniListUnavailable,
)


class BotUserError(Exception):
    """An error whose message is meant to be shown to the user as-is."""


class TriviaUnavailable(BotUserError):
    """Could not build a trivia question."""


def describe_error(exc: BaseException) -> Optional[str]:
    """User-facing text for errors we expect, or None for anything unexpected."""
    if isinstance(exc, BotUserError):
        return str(exc)
    if isinstance(exc, AniListNotFound):
        return "I couldn't find that on AniList."
    if isinstance(exc, AniListRateLimited):
        return (
            "AniList is limiting how fast I can ask for data. "
            f"Please try again in about {exc.retry_after} seconds."
        )
    if isinstance(exc, AniListUnavailable):
        return "AniList isn't responding right now. Please try again in a moment."
    if isinstance(exc, AniListError):
        return "AniList returned an error. Please try again later."
    return None

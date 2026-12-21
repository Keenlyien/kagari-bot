"""Text helpers: cleaning AniList descriptions, truncating, and hiding titles for trivia."""

import html
import re
from collections.abc import Iterable
from typing import Optional

_SPOILER_RE = re.compile(r"~!.*?!~", re.DOTALL)
_OPEN_SPOILER_RE = re.compile(r"~!.*", re.DOTALL)
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACES_RE = re.compile(r"[ \t\r\f\v]+")
_TITLE_SPLIT_RE = re.compile(r"\s*:\s*|\s+-\s+")

MASK = "▢▢▢"


def strip_markup(raw: Optional[str]) -> str:
    """Turn an AniList description into plain text. Spoiler-tagged parts are dropped entirely."""
    if not raw:
        return ""
    text = _SPOILER_RE.sub("", raw)
    text = _OPEN_SPOILER_RE.sub("", text)  # a spoiler that was never closed
    text = _BR_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = "\n".join(_SPACES_RE.sub(" ", line).strip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def truncate(text: str, limit: int) -> str:
    """Shorten to at most `limit` characters, cutting at a space when possible, plus an ellipsis."""
    if limit < 1:
        return ""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if not text[limit - 1].isspace():  # the cut landed inside a word, so back up to the last space
        space = cut.rfind(" ")
        if space >= int(limit * 0.6):
            cut = cut[:space]
    return cut.rstrip(" ,.;:-–—") + "…"


def redact_titles(text: str, names: Iterable[Optional[str]], mask: str = MASK) -> str:
    """Replace every occurrence of the given titles (and their pre-colon head) with a mask."""
    variants: set[str] = set()
    for name in names:
        if not name:
            continue
        name = name.strip()
        variants.add(name)
        head = _TITLE_SPLIT_RE.split(name, maxsplit=1)[0].strip()
        if len(head) >= 4:
            variants.add(head)
    usable = sorted((v for v in variants if len(v) >= 3), key=len, reverse=True)
    if not usable:
        return text
    pattern = re.compile(
        r"(?<!\w)(?:" + "|".join(re.escape(v) for v in usable) + r")(?!\w)", re.IGNORECASE
    )
    return pattern.sub(mask, text)

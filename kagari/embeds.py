"""Building Discord embeds from AniList media data."""

import re
from typing import Any, Optional

import discord
from discord.utils import escape_markdown

from kagari.textutil import strip_markup, truncate

DEFAULT_COLOR = 0x5865F2
GALLERY_URL = "https://anilist.co"  # embeds sharing one link are shown by Discord as one card
FORMAT_LABELS = {
    "TV": "TV",
    "TV_SHORT": "TV Short",
    "MOVIE": "Movie",
    "SPECIAL": "Special",
    "OVA": "OVA",
    "ONA": "ONA",
    "MUSIC": "Music",
}
STATUS_LABELS = {
    "FINISHED": "Finished",
    "RELEASING": "Airing",
    "NOT_YET_RELEASED": "Not yet released",
    "CANCELLED": "Cancelled",
    "HIATUS": "On hiatus",
}
SEASON_LABELS = {"WINTER": "Winter", "SPRING": "Spring", "SUMMER": "Summer", "FALL": "Fall"}
_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")

Media = dict[str, Any]


def display_title(title: Optional[dict[str, Any]]) -> str:
    title = title or {}
    return title.get("english") or title.get("romaji") or title.get("native") or "Unknown title"


def parse_color(value: Optional[str]) -> int:
    match = _HEX_COLOR_RE.match(value or "")
    return int(match.group(1), 16) if match else DEFAULT_COLOR


def _label(mapping: dict[str, str], value: Optional[str]) -> str:
    if not value:
        return "Unknown"
    return mapping.get(value, value.replace("_", " ").title())


def build_media_embed(
    media: Media, *, header: Optional[str] = None, footer: Optional[str] = None
) -> discord.Embed:
    title = display_title(media.get("title"))
    cover = media.get("coverImage") or {}
    embed = discord.Embed(
        title=truncate(title, 256),
        url=media.get("siteUrl") or None,
        color=parse_color(cover.get("color")),
    )
    if header:
        embed.set_author(name=truncate(header, 256))
    if cover.get("large"):
        embed.set_thumbnail(url=cover["large"])

    names = media.get("title") or {}
    others = [n for n in (names.get("romaji"), names.get("native")) if n and n != title]
    parts = []
    if others:
        parts.append("*" + escape_markdown(" · ".join(others), as_needed=True) + "*")
    synopsis = truncate(strip_markup(media.get("description")), 450)
    if synopsis:
        parts.append(escape_markdown(synopsis, as_needed=True))
    embed.description = "\n\n".join(parts) or "No synopsis available."

    episodes = media.get("episodes")
    episode_text = str(episodes) if episodes else "?"
    if media.get("duration"):
        episode_text += f" · {media['duration']} min"
    embed.add_field(name="Format", value=_label(FORMAT_LABELS, media.get("format")))
    embed.add_field(name="Episodes", value=episode_text)
    embed.add_field(name="Status", value=_label(STATUS_LABELS, media.get("status")))

    score = media.get("averageScore")
    embed.add_field(name="Score", value=f"{score / 10:.1f}/10" if score else "N/A")

    season, year = media.get("season"), media.get("seasonYear")
    if season and year:
        embed.add_field(name="Season", value=f"{_label(SEASON_LABELS, season)} {year}")
    elif year:
        embed.add_field(name="Year", value=str(year))

    studios = [
        s["name"] for s in ((media.get("studios") or {}).get("nodes") or []) if s and s.get("name")
    ]
    if studios:
        embed.add_field(name="Studio", value=truncate(", ".join(studios[:3]), 200))

    upcoming = media.get("nextAiringEpisode")
    if upcoming and upcoming.get("airingAt"):
        embed.add_field(
            name="Next episode",
            value=f"Ep {upcoming.get('episode', '?')} · <t:{int(upcoming['airingAt'])}:R>",
            inline=False,
        )

    genres = [g for g in (media.get("genres") or []) if g]
    if genres:
        embed.add_field(name="Genres", value=truncate(", ".join(genres[:8]), 300), inline=False)

    embed.set_footer(text=footer or "Data from AniList")
    return embed


def attach_covers(main: discord.Embed, covers: list[Optional[str]]) -> list[discord.Embed]:
    """Put up to two cover pictures in a row under `main`, which is returned first.

    Discord shows embeds that share the same link as a single card whose pictures sit in a row.
    So the first cover is the picture of `main`, and the second is an extra embed that holds
    nothing but its picture. Missing covers are skipped.
    """
    urls = [u for u in covers if isinstance(u, str) and u]
    embeds = [main]
    if urls:
        main.url = GALLERY_URL
        main.set_image(url=urls[0])
    if len(urls) > 1:
        embeds.append(discord.Embed(url=GALLERY_URL).set_image(url=urls[1]))
    return embeds

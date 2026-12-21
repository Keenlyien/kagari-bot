"""Seasons, spin-offs and related shows for /anime.

AniList has no "number of seasons". Every season is its own entry, linked to the next one by a
PREQUEL / SEQUEL relation. So seasons are counted by walking that chain, one request per step
(each request asks about up to 50 anime at once). The walk is capped, and when it runs out of
steps or budget the count is shown as "N+" instead of pretending to be exact.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

import discord
from discord.utils import escape_markdown

from kagari.anilist import AniListClient, AniListError
from kagari.embeds import FORMAT_LABELS
from kagari.textutil import truncate

log = logging.getLogger(__name__)

CHAIN_RELATIONS = ("PREQUEL", "SEQUEL")
# Order here is the order related shows are listed in.
RELATION_LABELS = {
    "PREQUEL": "Prequel",
    "SEQUEL": "Sequel",
    "SERIES": "Same series",
    "PARENT": "Parent story",
    "SIDE_STORY": "Side story",
    "SPIN_OFF": "Spin-off",
    "ALTERNATIVE": "Alternative version",
    "SUMMARY": "Summary",
    "CHARACTER": "Shared characters",
    "COMPILATION": "Compilation",
    "CONTAINS": "Contains",
    "OTHER": "Other",
}
SPIN_OFF_RELATIONS = ("SPIN_OFF", "SIDE_STORY")
MOVIE_RELATIONS = ("PREQUEL", "SEQUEL", "SERIES", "PARENT", "SIDE_STORY", "SPIN_OFF", "ALTERNATIVE")

MENU_LIMIT = 25  # Discord allows 25 options in one dropdown
MAX_WALK_REQUESTS = 4  # at most this many extra AniList requests per lookup
BATCH_SIZE = 50
ORDER_LINES = 8  # lines shown in "Series order"
EMBED_LIMIT = 6000  # Discord's limit for one embed, all text counted
UNKNOWN_DATE = (9999, 12, 31)

Json = dict[str, Any]


@dataclass(frozen=True)
class Related:
    id: int
    title: str
    relation: str  # an AniList relation, "SERIES" (further along the chain) or "SELF"
    format: Optional[str] = None
    status: Optional[str] = None
    episodes: Optional[int] = None
    year: Optional[int] = None
    start: tuple[int, int, int] = UNKNOWN_DATE

    @property
    def relation_label(self) -> str:
        return RELATION_LABELS.get(self.relation, self.relation.replace("_", " ").capitalize())

    @property
    def format_label(self) -> Optional[str]:
        if not self.format:
            return None
        return FORMAT_LABELS.get(self.format, self.format.replace("_", " ").title())


@dataclass
class Franchise:
    members: list[Related] = field(
        default_factory=list
    )  # the chain, current show included, by date
    others: list[Related] = field(default_factory=list)  # related, but not part of the chain
    menu: list[Related] = field(default_factory=list)  # what the dropdown offers (at most 25)
    hidden: int = 0  # related shows that did not fit in the dropdown
    seasons: int = 0
    movies: int = 0
    spin_offs: int = 0
    complete: bool = True  # False when the walk was cut short, so counts are "at least"
    current_id: Optional[int] = None


# ---------------------------------------------------------------- parsing


def _title(node: Json) -> str:
    titles = node.get("title") or {}
    return titles.get("english") or titles.get("romaji") or "Unknown title"


def _start(node: Json) -> tuple[int, int, int]:
    date = node.get("startDate") or {}
    year = date.get("year") or node.get("seasonYear")
    if not year:
        return UNKNOWN_DATE
    return (int(year), int(date.get("month") or 12), int(date.get("day") or 31))


def _entry(node: Any, relation: str) -> Optional[Related]:
    """A Related from an AniList media node, or None for manga, adult or unusable nodes."""
    if not isinstance(node, dict) or not isinstance(node.get("id"), int):
        return None
    if (node.get("type") or "ANIME") != "ANIME" or node.get("isAdult"):
        return None
    start = _start(node)
    return Related(
        id=node["id"],
        title=_title(node),
        relation=relation,
        format=node.get("format"),
        status=node.get("status"),
        episodes=node.get("episodes") or None,
        year=start[0] if start != UNKNOWN_DATE else None,
        start=start,
    )


def _edges(media: Json) -> list[tuple[str, Any]]:
    edges = (media.get("relations") or {}).get("edges") or []
    return [
        (edge.get("relationType") or "OTHER", edge.get("node"))
        for edge in edges
        if isinstance(edge, dict)
    ]


def _relation_rank(relation: str) -> int:
    kinds = list(RELATION_LABELS)
    return kinds.index(relation) if relation in kinds else len(kinds)


def season_formats(current_format: Optional[str]) -> tuple[str, ...]:
    """Which formats count as a "season". ONA covers streaming-only series."""
    return ("TV_SHORT",) if current_format == "TV_SHORT" else ("TV", "ONA")


# ---------------------------------------------------------------- building


async def build_franchise(client: AniListClient, media: Json) -> Franchise:
    """Everything /anime shows about a show's series. A failed walk just ends early."""
    current_id = media.get("id")
    current = _entry(media, "SELF") or Related(
        id=current_id or 0, title=_title(media), relation="SELF"
    )

    direct: dict[int, Related] = {}
    for relation, node in _edges(media):
        related = _entry(node, relation)
        if related and related.id != current_id and related.id not in direct:
            direct[related.id] = related

    chain = {r.id: r for r in direct.values() if r.relation in CHAIN_RELATIONS}
    seen = {current_id, *chain}  # ids already in the chain or queued for a look
    frontier = list(chain)  # chain members whose own relations we have not read yet
    complete = True
    requests = 0
    while frontier:
        if requests >= MAX_WALK_REQUESTS:
            complete = False
            break
        batch, frontier = frontier[:BATCH_SIZE], frontier[BATCH_SIZE:]
        requests += 1
        try:
            nodes = await client.get_relations(batch)
        except AniListError as exc:
            log.warning("Could not finish walking the series of %s: %s", current_id, exc)
            complete = False
            break
        for node in nodes:
            for relation, neighbour in _edges(node):
                if relation not in CHAIN_RELATIONS:
                    continue
                related = _entry(neighbour, "SERIES")
                if related and related.id not in seen:
                    seen.add(related.id)
                    chain[related.id] = related
                    frontier.append(related.id)

    members = sorted([current, *chain.values()], key=lambda r: (r.start, r.id))
    others = sorted(
        (r for r in direct.values() if r.id not in chain),
        key=lambda r: (_relation_rank(r.relation), r.start, r.id),
    )

    ordered = [m for m in members if m.id != current.id] + others
    menu = ordered[:MENU_LIMIT]

    formats = season_formats(media.get("format"))
    movie_pool = [m for m in members if m.format == "MOVIE"] + [
        o for o in others if o.format == "MOVIE" and o.relation in MOVIE_RELATIONS
    ]
    return Franchise(
        members=members,
        others=others,
        menu=menu,
        hidden=len(ordered) - len(menu),
        seasons=sum(1 for m in members if m.format in formats),
        movies=len(movie_pool),
        spin_offs=sum(1 for o in others if o.relation in SPIN_OFF_RELATIONS),
        complete=complete,
        current_id=current.id,
    )


# ---------------------------------------------------------------- showing it


def _episodes(count: int) -> str:
    return f"{count} ep" if count == 1 else f"{count} eps"


def _plural(count: int, singular: str, plural: Optional[str] = None) -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def summary_text(franchise: Franchise) -> str:
    """One line: '3 seasons · 1 movie · 2 spin-offs · 4 other related'."""
    plus = "" if franchise.complete else "+"
    parts = []
    if franchise.seasons:
        word = "season" if franchise.seasons == 1 and franchise.complete else "seasons"
        parts.append(f"{franchise.seasons}{plus} {word}")
    if franchise.movies:
        parts.append(_plural(franchise.movies, "movie"))
    if franchise.spin_offs:
        parts.append(
            _plural(franchise.spin_offs, "spin-off / side story", "spin-offs / side stories")
        )
    shown_others = len(franchise.others) - franchise.spin_offs
    if shown_others > 0:
        parts.append(f"{shown_others} other related")
    if len(franchise.members) == 1 and not franchise.others:
        parts.append("no related anime found")
    if not franchise.complete:
        parts.append("(series is longer than I could look up)")
    return " · ".join(parts) or "No related anime found."


def _clean(text: str, limit: int) -> str:
    return escape_markdown(truncate(text, limit), as_needed=True)


def order_text(franchise: Franchise) -> str:
    """The chain in release order, current show marked, a window of ORDER_LINES lines."""
    members = franchise.members
    index = next((i for i, m in enumerate(members) if m.id == franchise.current_id), 0)
    first = max(0, min(index - 3, len(members) - ORDER_LINES))
    last = min(len(members), first + ORDER_LINES)

    lines = []
    if first > 0:
        lines.append(f"… {first} earlier")
    for position in range(first, last):
        member = members[position]
        details = [d for d in (str(member.year) if member.year else None, member.format_label) if d]
        if member.episodes:
            details.append(_episodes(member.episodes))
        marker = "▶ " if member.id == franchise.current_id else ""
        title = _clean(member.title, 50)
        title = f"**{title}**" if marker else title
        suffix = f" ({' · '.join(details)})" if details else ""
        lines.append(f"{position + 1}. {marker}{title}{suffix}")
    if last < len(members):
        lines.append(f"… {len(members) - last} more")
    return "\n".join(lines)


def related_text(franchise: Franchise) -> str:
    """Related shows that are not in the chain, grouped by kind."""
    groups: dict[str, list[Related]] = {}
    for related in franchise.others:
        groups.setdefault(related.relation_label, []).append(related)
    lines = []
    for label, items in groups.items():
        names = [_clean(r.title, 40) for r in items[:4]]
        extra = f" +{len(items) - 4}" if len(items) > 4 else ""
        lines.append(f"**{label}:** {', '.join(names)}{extra}")
    text = "\n".join(lines)
    if franchise.hidden:
        text += f"\n*{franchise.hidden} more are not in the menu.*"
    return truncate(text, 1000)


def _add_field(embed: discord.Embed, name: str, value: str) -> None:
    """Adds a field only if the embed stays inside Discord's limits."""
    if not value or len(embed.fields) >= 25:
        return
    if len(embed) + len(name) + len(value) > EMBED_LIMIT:
        return
    embed.add_field(name=name, value=value[:1024], inline=False)


def add_franchise_fields(embed: discord.Embed, franchise: Franchise) -> None:
    _add_field(embed, "Series", summary_text(franchise))
    if len(franchise.members) > 1:
        _add_field(embed, "Series order", order_text(franchise))
    if franchise.others:
        _add_field(embed, "Related", related_text(franchise))
    if franchise.menu:
        base = embed.footer.text or "Data from AniList"
        embed.set_footer(text=truncate(f"{base} · Open a related show from the menu below", 2048))


def menu_description(related: Related) -> str:
    parts = [related.relation_label, related.format_label]
    if related.year:
        parts.append(str(related.year))
    if related.episodes:
        parts.append(_episodes(related.episodes))
    return truncate(" · ".join(p for p in parts if p), 100)

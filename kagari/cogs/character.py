"""/character — look up an anime character: picture, series, voice actors and their other roles."""

import logging
import re
from dataclasses import dataclass
from typing import Any, NamedTuple, Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown

from kagari.anilist import AniListError, AniListNotFound
from kagari.catalog import normalize
from kagari.cogs.lookup import MAX_CHOICES, search_choice
from kagari.embeds import DEFAULT_COLOR, display_title
from kagari.errors import describe_error
from kagari.textutil import strip_markup, truncate

log = logging.getLogger(__name__)

DESCRIPTION_LIMIT = 600  # characters of the character's bio shown on the card
MENU_TIMEOUT = 600  # seconds; shorter than the 15 minutes Discord allows for editing the message
MAX_MENU_OPTIONS = 25  # Discord's limit for one dropdown
MIN_SUGGEST_CHARS = 2  # letters typed before the saved names are searched (see CharacterPool)
VOICE_ACTORS_SHOWN = 2  # per language; a character can have many (young and adult versions, dubs)
LANGUAGE_NAMES = {"JAPANESE": "Japanese", "ENGLISH": "English"}
ROLE_LABELS = {
    "MAIN": "Main character",
    "SUPPORTING": "Supporting character",
    "BACKGROUND": "Background character",
}

Json = dict[str, Any]

_ID_RE = re.compile(r"id:(\d{1,9})")  # what picking a suggestion puts in the box
_IMAGE_SYNTAX_RE = re.compile(r"\b(?:img|webm|youtube)\d*\([^)]*\)", re.IGNORECASE)
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_UNDERLINE_BOLD_RE = re.compile(r"__(.+?)__", re.DOTALL)
_HEADING_RE = re.compile(r"(?m)^[ \t]*#+[ \t]*")


# ---------------------------------------------------------------- finding the right character


def display_name(character: Json) -> str:
    name = character.get("name") or {}
    return name.get("full") or name.get("native") or "Unknown character"


def _match_tier(query: str, character: Json) -> int:
    """0: a name is exactly what was typed. 1: every typed word is a word of a name. 2: the rest."""
    name = character.get("name") or {}
    candidates = [name.get("full"), name.get("native"), *(name.get("alternative") or [])]
    names = [normalize(n) for n in candidates if isinstance(n, str) and n]
    if query in names:
        return 0
    words = query.split()
    if words and any(all(w in set(n.split()) for w in words) for n in names):
        return 1
    return 2


def rank_matches(query: str, characters: list[Json]) -> list[Json]:
    """Best match first: closest name, then the most favourited, then AniList's own order."""
    wanted = normalize(query)
    ordered = sorted(
        enumerate(characters),
        key=lambda pair: (
            _match_tier(wanted, pair[1]),
            -(pair[1].get("favourites") or 0),
            pair[0],
        ),
    )
    seen: set[int] = set()
    result = []
    for _, character in ordered:
        if character["id"] in seen:
            continue
        seen.add(character["id"])
        result.append(character)
    return result[:MAX_MENU_OPTIONS]


def first_show(character: Json) -> Optional[str]:
    """The title of the character's most popular anime, from a search result."""
    nodes = (character.get("media") or {}).get("nodes") or []
    return display_title(nodes[0].get("title")) if nodes and nodes[0] else None


# ---------------------------------------------------------------- roles and voice actors


class Actor(NamedTuple):
    """A voice actor. The id is what finds their other characters (None when AniList sent none)."""

    id: Optional[int]
    name: str


@dataclass(frozen=True)
class Role:
    """One anime the character appears in."""

    media_id: int
    title: str
    year: Optional[int]
    format: Optional[str]
    role: Optional[str]
    japanese: tuple[Actor, ...]
    english: tuple[Actor, ...]

    def actors(self, language: str) -> tuple[Actor, ...]:
        return self.japanese if language == "JAPANESE" else self.english


def _actors(raw: Any) -> tuple[Actor, ...]:
    found: list[Actor] = []
    for actor in raw if isinstance(raw, list) else []:
        actor = actor or {}
        full = (actor.get("name") or {}).get("full")
        if not isinstance(full, str) or not full.strip():
            continue
        name = full.strip()
        actor_id = actor.get("id")
        if name not in [a.name for a in found]:
            found.append(Actor(actor_id if isinstance(actor_id, int) else None, name))
    return tuple(found)


def lead_actor(role: Role, language: str) -> Optional[Actor]:
    """The first listed voice actor in that language whose other roles can be looked up."""
    return next((a for a in role.actors(language) if a.id is not None), None)


def voiced_options(edges: list[Json], current_id: Optional[int]) -> list[tuple[int, str, str]]:
    """(character id, name, short description) for a voice actor's other characters.

    The character being shown is left out, each character appears once, and 25 is the most
    Discord's dropdown can hold.
    """
    options: list[tuple[int, str, str]] = []
    seen = {current_id}
    for edge in edges:
        node = edge.get("node") or {}
        character_id = node.get("id")
        if character_id in seen or not isinstance(character_id, int):
            continue
        seen.add(character_id)
        media = (edge.get("media") or [{}])[0]
        details = [ROLE_LABELS.get(edge.get("role") or ""), None]
        title = display_title(media.get("title")) if media.get("title") else None
        if title:
            year = media.get("seasonYear")
            details[1] = f"{title} ({year})" if year else title
        options.append(
            (
                character_id,
                (node.get("name") or {}).get("full") or "Unknown character",
                " · ".join(d for d in details if d),
            )
        )
    return options[:MAX_MENU_OPTIONS]


def build_roles(character: Json) -> list[Role]:
    """The character's anime roles, most popular show first, each show once."""
    roles: list[Role] = []
    seen: set[int] = set()
    for edge in (character.get("media") or {}).get("edges") or []:
        node = (edge or {}).get("node") or {}
        media_id = node.get("id")
        if not isinstance(media_id, int) or media_id in seen or node.get("isAdult"):
            continue
        seen.add(media_id)
        roles.append(
            Role(
                media_id=media_id,
                title=display_title(node.get("title")),
                year=node.get("seasonYear"),
                format=node.get("format"),
                role=edge.get("characterRole"),
                japanese=_actors(edge.get("japanese")),
                english=_actors(edge.get("english")),
            )
        )
    return roles


# ---------------------------------------------------------------- the card


def clean_bio(raw: Optional[str], limit: int = DESCRIPTION_LIMIT) -> str:
    """AniList's character text as Discord text: no spoilers, pictures, links or giant headings.

    AniList writes bold as __text__, which Discord would underline, so it becomes **text**.
    """
    text = strip_markup(raw)
    text = _IMAGE_SYNTAX_RE.sub("", text)
    text = _LINK_RE.sub(r"\1", text)
    text = _UNDERLINE_BOLD_RE.sub(r"**\1**", text)
    text = _HEADING_RE.sub("", text)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    text = truncate(text, limit)
    if text.count("**") % 2:  # the cut landed inside a bold part
        index = text.rfind("**")
        text = text[:index] + text[index + 2 :]
    return text


def _voice_line(label: str, actors: tuple[Actor, ...]) -> str:
    shown = ", ".join(escape_markdown(a.name) for a in actors[:VOICE_ACTORS_SHOWN])
    if len(actors) > VOICE_ACTORS_SHOWN:
        shown += f" +{len(actors) - VOICE_ACTORS_SHOWN} more"
    return f"🎙️ {label}: {shown}"


def build_character_embed(character: Json, role: Role) -> discord.Embed:
    """The card: name, series and role, voice actors, and a short bio."""
    name = character.get("name") or {}
    embed = discord.Embed(
        title=truncate(display_name(character), 256),
        url=character.get("siteUrl") or None,
        color=DEFAULT_COLOR,
    )
    image = (character.get("image") or {}).get("large")
    if image:
        embed.set_thumbnail(url=image)

    parts = []
    native = name.get("native")
    if native and native != display_name(character):
        parts.append("*" + escape_markdown(native) + "*")

    series = f"📺 **{escape_markdown(truncate(role.title, 150))}**"
    if role.year:
        series += f" ({role.year})"
    series += f" · {ROLE_LABELS.get(role.role or '', 'Character')}"
    lines = [series]
    if role.japanese:
        lines.append(_voice_line("Japanese", role.japanese))
    if role.english:
        lines.append(_voice_line("English", role.english))
    if not role.japanese and not role.english:
        lines.append("🎙️ No voice actor listed")
    parts.append("\n".join(lines))

    bio = clean_bio(character.get("description"))
    parts.append(bio or "No description available.")
    embed.description = "\n\n".join(parts)

    favourites = character.get("favourites")
    footer = "Data from AniList"
    if isinstance(favourites, int) and favourites > 0:
        footer = f"❤️ {favourites:,} favourites · {footer}"
    embed.set_footer(text=footer)
    return embed


def not_found_message(query: str) -> str:
    safe = discord.utils.escape_mentions(discord.utils.escape_markdown(truncate(query, 80)))
    return (
        f"I couldn't find an anime character matching **{safe}**. "
        "Try another spelling, or just their first or last name."
    )


# ---------------------------------------------------------------- the dropdowns


class MatchSelect(discord.ui.Select):
    def __init__(self, matches: list[Json]):
        options = [
            discord.SelectOption(
                label=truncate(display_name(c), 100),
                value=str(c["id"]),
                description=truncate(f"From {first_show(c)}", 100) if first_show(c) else None,
            )
            for c in matches
        ]
        super().__init__(
            placeholder=f"Other matches ({len(options)}): pick a character",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view.pick_character(interaction, int(self.values[0]), via_matches=True)


class VoicedSelect(discord.ui.Select):
    """The other characters the character's voice actor plays ("Other roles")."""

    def __init__(self, actor: Actor, language: str, options: list[tuple[int, str, str]]):
        super().__init__(
            placeholder=truncate(
                f"Other roles of {actor.name} ({LANGUAGE_NAMES[language]}): pick a character", 150
            ),
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=truncate(name, 100) or "Unknown character",
                    value=str(character_id),
                    description=truncate(description, 100) or None,
                )
                for character_id, name, description in options
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view.pick_character(interaction, int(self.values[0]), via_matches=False)


class VoiceButton(discord.ui.Button):
    """Switches the "Other roles" dropdown between the Japanese and the English voice actor."""

    def __init__(self, language: str):
        super().__init__(
            style=discord.ButtonStyle.secondary, label=f"Voice: {LANGUAGE_NAMES[language]}"
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view.switch_voice(interaction)


class CharacterView(discord.ui.View):
    """The card with its controls: other characters of that name, the voice actor's other roles,
    and a button that picks whose other roles those are (the Japanese or the English actor).

    Japanese and English actors are different people, so each has their own list. Only the person
    who ran the command can use the controls. Call `load_voiced()` once before sending the card.
    """

    COMMAND = "/character"  # named in the message shown to anyone else who presses a control

    def __init__(self, anilist, owner_id: int, matches: list[Json], character: Json):
        super().__init__(timeout=MENU_TIMEOUT)
        self.anilist = anilist
        self.owner_id = owner_id
        self.matches = matches
        self.message: Optional[discord.Message] = None
        self.busy = False
        self.in_search = True  # False once the card has moved on through Other roles
        self.language = "JAPANESE"
        self.voiced: list[tuple[int, str, str]] = []
        self._show(character)

    def _show(self, character: Json) -> None:
        """Make `character` the card. Their first (most popular) show decides the role shown."""
        self.character = character
        roles = build_roles(character)
        # AniList never sends a character without a role here, but a card must not crash if it does
        self.role = roles[0] if roles else Role(0, "an unknown show", None, None, None, (), ())
        available = self.languages()
        if self.language not in available and available:
            self.language = available[0]
        self.actor = lead_actor(self.role, self.language)
        self.voiced = []
        self._rebuild()

    def languages(self) -> list[str]:
        """The languages in which this card's character has a voice actor we can look up."""
        return [lang for lang in LANGUAGE_NAMES if lead_actor(self.role, lang)]

    def _rebuild(self) -> None:
        self.clear_items()
        # The matches are the results of the search that was typed. Once someone is picked through
        # Other roles the card has left that search, so they are hidden for good.
        # The dropdown holds 25 at most, so the most popular (most favourited) come first.
        others = sorted(
            (m for m in self.matches if m["id"] != self.character.get("id")),
            key=lambda m: -(m.get("favourites") or 0),
        )
        if self.in_search and others:
            self.add_item(MatchSelect(others[:MAX_MENU_OPTIONS]))
        if self.actor and self.voiced:
            self.add_item(VoicedSelect(self.actor, self.language, self.voiced))
        if len(self.languages()) > 1:  # a switch is pointless when only one language has an actor
            self.add_item(VoiceButton(self.language))

    async def _fetch_voiced(self, actor: Actor) -> list[tuple[int, str, str]]:
        edges = await self.anilist.get_voiced_characters(actor.id)
        return voiced_options(edges, self.character.get("id"))

    async def load_voiced(self) -> None:
        """Fetch the other roles of the shown voice actor. The card works without them."""
        if self.actor:
            try:
                self.voiced = await self._fetch_voiced(self.actor)
            except AniListError as exc:
                log.warning("Could not load the other roles of %s: %s", self.actor.name, exc)
                self.voiced = []
        self._rebuild()

    def embed(self) -> discord.Embed:
        return build_character_embed(self.character, self.role)

    @property
    def has_menus(self) -> bool:
        return bool(self.children)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                f"These controls belong to whoever ran {self.COMMAND}. Run it yourself to explore!",
                ephemeral=True,
            )
            return False
        return True

    async def pick_character(
        self, interaction: discord.Interaction, character_id: int, *, via_matches: bool = True
    ) -> None:
        """Show another character: one of the search matches, or (not `via_matches`) one of the
        voice actor's other roles, which leaves the search behind."""
        if self.busy:  # a second pick while the first is still loading
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()
            try:
                character = await self.anilist.get_character(character_id)
            except AniListError as exc:
                await interaction.followup.send(
                    describe_error(exc) or "I couldn't load that character.", ephemeral=True
                )
                return
            self.in_search = self.in_search and via_matches
            self._show(character)
            await self.load_voiced()
            await interaction.edit_original_response(embed=self.embed(), view=self)
        finally:
            self.busy = False

    async def switch_voice(self, interaction: discord.Interaction) -> None:
        """Switch between the Japanese and the English voice actor's other roles."""
        if self.busy:
            await interaction.response.defer()
            return
        self.busy = True
        try:
            await interaction.response.defer()
            languages = self.languages()
            if len(languages) < 2:  # nothing to switch to
                return
            language = languages[(languages.index(self.language) + 1) % len(languages)]
            actor = lead_actor(self.role, language)
            try:
                voiced = await self._fetch_voiced(actor)
            except AniListError as exc:
                await interaction.followup.send(
                    describe_error(exc) or "I couldn't load that voice actor's roles.",
                    ephemeral=True,
                )
                return
            self.language, self.actor, self.voiced = language, actor, voiced
            self._rebuild()
            await interaction.edit_original_response(embed=self.embed(), view=self)
        finally:
            self.busy = False

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


# ---------------------------------------------------------------- the command


class CharacterCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(
        name="character", description="Look up an anime character: picture, series, voice actors"
    )
    @app_commands.describe(name="The character's name, e.g. Frieren or Lelouch")
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def character(
        self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 100]
    ):
        query = name.strip()
        if not normalize(query):
            await interaction.response.send_message(
                "Please type a character's name.", ephemeral=True
            )
            return
        await interaction.response.defer()

        picked = _ID_RE.fullmatch(query)
        if picked:  # one of the suggestions: exactly that character, no search
            matches: list[Json] = []
            try:
                character = await self.bot.anilist.get_character(int(picked.group(1)))
            except AniListNotFound:
                await interaction.followup.send(
                    "I couldn't find that character any more. Try typing their name instead."
                )
                return
        else:
            matches = rank_matches(query, await self.bot.anilist.search_characters(query))
            if not matches:
                await self._say_not_found(interaction, query)
                return
            try:
                character = await self.bot.anilist.get_character(matches[0]["id"])
            except AniListNotFound:
                await self._say_not_found(interaction, query)
                return

        view = CharacterView(self.bot.anilist, interaction.user.id, matches, character)
        await view.load_voiced()
        kwargs: dict[str, Any] = {"embed": view.embed(), "wait": True}
        if view.has_menus:
            kwargs["view"] = view
        sent = await interaction.followup.send(**kwargs)
        if view.has_menus:
            view.message = sent

    def suggest(self, current: str) -> list[app_commands.Choice[str]]:
        """Suggestions from the saved list of popular characters (no AniList request).

        Before anything is typed: random popular characters, different every time. Then: names that
        fit what was typed, and a plain search of the text for a character the list does not have.
        """
        text = current.strip()
        pool = self.bot.characters
        if not text:
            picks = pool.popular_names(MAX_CHOICES)
            return [app_commands.Choice(name=truncate(n, 100), value=f"id:{i}") for i, n in picks]
        wanted = normalize(text)
        if not wanted:  # only symbols: nothing can match
            return [search_choice(text)]
        picks = pool.search_names(text, MAX_CHOICES)
        choices = [app_commands.Choice(name=truncate(n, 100), value=f"id:{i}") for i, n in picks]
        if len(wanted) >= MIN_SUGGEST_CHARS and not any(normalize(n) == wanted for _, n in picks):
            choices = choices[: MAX_CHOICES - 1] + [search_choice(text)]
        return choices

    @character.autocomplete("name")
    async def character_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return self.suggest(current)

    @staticmethod
    async def _say_not_found(interaction: discord.Interaction, query: str) -> None:
        await interaction.followup.send(
            not_found_message(query), allowed_mentions=discord.AllowedMentions.none()
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(CharacterCog(bot))

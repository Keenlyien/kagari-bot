"""/guess-character — guess the anime character from their description with the name hidden.

It is /trivia's round (four buttons, a streak, a Next button) with characters instead of shows. The
character comes from the bot's local list of the 5,000 most favourited ones, and the three wrong
answers are other names from the same list, so a round costs one AniList request.
"""

import logging
import random
import re
import unicodedata
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown

from kagari.anilist import AniListNotFound
from kagari.cogs.character import build_roles, clean_bio, display_name
from kagari.cogs.trivia import (
    LABEL_LIMIT,
    MAX_CLUE_CHARS,
    MIN_CLUE_CHARS,
    OPTIONS,
    Question,
    StreakTracker,
    TriviaView,
    question_embed,
)
from kagari.db import GUESS_CHARACTER
from kagari.errors import BotUserError, TriviaUnavailable
from kagari.textutil import MASK, redact_titles, truncate

log = logging.getLogger(__name__)

MAX_TRIES = 4  # characters tried for one round (some have no usable description)
MIN_NAME_PART = 3  # shorter name parts ("Ai") would blank out ordinary words
_LABEL_LINE_RE = re.compile(r"^[^:\n]{1,30}:\s*\S.{0,60}$")  # "Height: 162 cm", "Race: Hanyou"

Json = dict[str, Any]


def hidden_names(character: Json) -> list[str]:
    """Everything that would give the character away: the name, its parts and the nicknames."""
    name = character.get("name") or {}
    full = name.get("full") or ""
    names = [full, name.get("native"), *(name.get("alternative") or [])]
    names += [part for part in re.split(r"[\s,]+", full) if len(part) >= MIN_NAME_PART]
    return [n for n in names if isinstance(n, str) and n.strip()]


def hidden_titles(character: Json) -> list[str]:
    """The names of every show the character is in (a bio often says where they are from)."""
    titles: list[str] = []
    for edge in (character.get("media") or {}).get("edges") or []:
        title = ((edge or {}).get("node") or {}).get("title") or {}
        titles += [title.get("romaji"), title.get("english"), title.get("native")]
    return [t for t in titles if isinstance(t, str) and t.strip()]


_LONG_VOWELS = (
    ("ou", "o"),
    ("oo", "o"),
    ("oh", "o"),
    ("uu", "u"),
    ("aa", "a"),
    ("ii", "i"),
    ("ee", "e"),
)
_VOWEL_PATTERNS = {  # a vowel as written plain, doubled, or with a macron
    "o": "(?:o(?:u|o|h)?|ō)",
    "u": "(?:u{1,2}|ū)",
    "a": "(?:a{1,2}|ā)",
    "i": "(?:i{1,2}|ī)",
    "e": "(?:e{1,2}|ē)",
}


def spelling_pattern(name: str) -> str:
    """A regex for `name` in any common romanization: "Sentarou", "Sentaro" and "Sentarō" all match.

    AniList spells a name one way and a bio often another (long vowels written ou / o / ō, uu / u).
    """
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", name.casefold()) if not unicodedata.combining(c)
    )
    for long, short in _LONG_VOWELS:
        plain = plain.replace(long, short)
    return "".join(_VOWEL_PATTERNS.get(c) or re.escape(c) for c in plain)


def redact_spellings(text: str, names: list[str]) -> str:
    """Mask every spelling variant of the given names (whole words only)."""
    patterns = sorted({spelling_pattern(n) for n in names if len(n.strip()) >= MIN_NAME_PART})
    if not patterns:
        return text
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(patterns) + r")(?!\w)", re.IGNORECASE)
    return pattern.sub(MASK, text)


def make_clue(character: Json) -> str:
    """The character's bio with their name and shows hidden and the fact sheet lines removed."""
    text = clean_bio(character.get("description"), limit=4000).replace("**", "")
    lines = [line for line in text.split("\n") if not _LABEL_LINE_RE.match(line.strip())]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    names = hidden_names(character)
    text = redact_titles(text, names + hidden_titles(character))
    text = redact_spellings(text, names)
    return truncate(text, MAX_CLUE_CHARS)


def build_question(character: Json, pool, rng: random.Random) -> Optional[Question]:
    """A round about `character`, or None if the bio is too short or no wrong answers exist."""
    clue = make_clue(character)
    if len(clue) < MIN_CLUE_CHARS or not isinstance(character.get("id"), int):
        return None
    answer = display_name(character)
    others = pool.pick_others(character["id"], OPTIONS - 1, rng)
    if len(others) < OPTIONS - 1:
        return None
    options = [(i, truncate(n, LABEL_LIMIT)) for i, n in others]
    options.append((character["id"], truncate(answer, LABEL_LIMIT)))
    rng.shuffle(options)

    roles = build_roles(character)
    detail = None
    if roles:
        year = f" ({roles[0].year})" if roles[0].year else ""
        detail = f"From **{escape_markdown(roles[0].title, as_needed=True)}**{year}"
    return Question(
        answer_id=character["id"],
        answer_title=answer,
        answer_url=character.get("siteUrl"),
        cover_url=(character.get("image") or {}).get("large"),
        color=0x5865F2,
        clue=clue,
        options=options,
        heading="🎭 Guess the character",
        prompt="Who is this character?",
        command="/guess-character",
        detail=detail,
    )


class GuessCharacterCog(commands.Cog):
    def __init__(self, bot, rng: Optional[random.Random] = None):
        self.bot = bot
        self.rng = rng or random.Random()
        self.streaks = StreakTracker()

    async def save_round(self, user_id: int, correct: bool, streak: int) -> None:
        """Remember the answer. Runs after the reply is out; a failure never breaks a round."""
        try:
            await self.bot.stats.record_round(
                user_id, GUESS_CHARACTER, correct=correct, streak=streak
            )
        except BotUserError as exc:
            log.warning("Could not save a guess-character round for %s: %s", user_id, exc)

    async def new_round(self, owner_id: int) -> tuple[discord.Embed, TriviaView]:
        pool = self.bot.characters
        if not pool.guessable:
            raise TriviaUnavailable(
                "I'm still building my list of characters (it takes about 10 minutes after "
                "the very first start). Please try again in a little while."
            )
        for _ in range(MAX_TRIES):
            try:
                character = await self.bot.anilist.get_character(self.rng.choice(pool.ids))
            except AniListNotFound:
                continue  # gone from AniList, or only adult-only roles left
            question = build_question(character, pool, self.rng)
            if question:
                view = TriviaView(self, owner_id, question)
                return question_embed(question, self.streaks.get(owner_id)), view
        raise TriviaUnavailable("I couldn't put a question together just now. Please try again.")

    @app_commands.command(
        name="guess-character",
        description="Guess the anime character from their description and build a streak",
    )
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def guess_character(self, interaction: discord.Interaction):
        await interaction.response.defer()
        embed, view = await self.new_round(interaction.user.id)
        view.message = await interaction.followup.send(embed=embed, view=view, wait=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GuessCharacterCog(bot))

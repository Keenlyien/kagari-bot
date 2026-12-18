"""/trivia — guess the anime from a synopsis with its title hidden; keeps a streak per person."""

import logging
import random
from dataclasses import dataclass
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown

from kagari.anilist import AniListError
from kagari.db import TRIVIA
from kagari.embeds import display_title, parse_color
from kagari.errors import BotUserError, TriviaUnavailable, describe_error
from kagari.textutil import redact_titles, strip_markup, truncate

log = logging.getLogger(__name__)

POOL_PAGES = 10  # questions come from the top 500 most popular anime, so they're guessable
OPTIONS = 4
MIN_CLUE_CHARS = 80
MAX_CLUE_CHARS = 350
LABEL_LIMIT = 80  # Discord's button label limit
ROUND_SECONDS = 60


@dataclass
class Question:
    answer_id: int
    answer_title: str
    answer_url: Optional[str]
    cover_url: Optional[str]
    color: int
    clue: str
    options: list[tuple[int, str]]  # (media id, button label)
    # /guess-character reuses the round: only these words differ
    heading: str = "🎯 Guess the anime"
    prompt: str = "Which anime is this?"
    command: str = "/trivia"
    detail: Optional[str] = None  # shown under the answer, e.g. the show a character is from


def _label(media: dict) -> str:
    return truncate(display_title(media.get("title")), LABEL_LIMIT)


def make_clue(media: dict) -> str:
    """The synopsis with the title (and alternative titles) hidden, shortened."""
    titles = media.get("title") or {}
    names = [titles.get("romaji"), titles.get("english"), titles.get("native")]
    names += media.get("synonyms") or []
    text = redact_titles(strip_markup(media.get("description")), names)
    return truncate(text, MAX_CLUE_CHARS)


def build_question(pool: list[dict], rng: random.Random) -> Optional[Question]:
    """One question from a page of anime, or None if the page can't make one."""
    candidates = [m for m in pool if m and m.get("id")]
    rng.shuffle(candidates)
    for answer in candidates:
        clue = make_clue(answer)
        if len(clue) < MIN_CLUE_CHARS:
            continue
        answer_label = _label(answer)
        taken = {answer_label.casefold()}
        distractors = []
        for other in candidates:
            label = _label(other)
            if other is answer or label.casefold() in taken:
                continue
            taken.add(label.casefold())
            distractors.append((other["id"], label))
            if len(distractors) == OPTIONS - 1:
                break
        if len(distractors) < OPTIONS - 1:
            continue
        options = distractors + [(answer["id"], answer_label)]
        rng.shuffle(options)
        cover = answer.get("coverImage") or {}
        return Question(
            answer_id=answer["id"],
            answer_title=display_title(answer.get("title")),
            answer_url=answer.get("siteUrl"),
            cover_url=cover.get("large"),
            color=parse_color(cover.get("color")),
            clue=clue,
            options=options,
        )
    return None


class StreakTracker:
    """Current and best streak per user. Kept in memory, so it resets when the bot restarts."""

    def __init__(self) -> None:
        self._data: dict[int, tuple[int, int]] = {}

    def record(self, user_id: int, correct: bool) -> tuple[int, int]:
        current, best = self._data.get(user_id, (0, 0))
        current = current + 1 if correct else 0
        best = max(best, current)
        self._data[user_id] = (current, best)
        return current, best

    def get(self, user_id: int) -> tuple[int, int]:
        return self._data.get(user_id, (0, 0))


def question_embed(question: Question, streak: tuple[int, int]) -> discord.Embed:
    clue = "\n".join(
        "> " + escape_markdown(line, as_needed=True)
        for line in question.clue.splitlines()
        if line.strip()
    )
    embed = discord.Embed(
        title=question.heading,
        description=f"{clue}\n\n{question.prompt}",
        color=0x5865F2,
    )
    embed.set_footer(text=f"Streak: {streak[0]} · Best: {streak[1]} · {ROUND_SECONDS}s to answer")
    return embed


def result_embed(
    question: Question, *, correct: bool, timed_out: bool, streak: tuple[int, int]
) -> discord.Embed:
    name = escape_markdown(question.answer_title, as_needed=True)
    if correct:
        heading = "✅ Correct!"
    elif timed_out:
        heading = "⌛ Time's up!"
    else:
        heading = "❌ Not quite!"
    embed = discord.Embed(
        title=heading,
        description=f"It was **{name}**." + (f"\n{question.detail}" if question.detail else ""),
        url=question.answer_url or None,
        color=0x57F287 if correct else 0xED4245,
    )
    if question.cover_url:
        embed.set_thumbnail(url=question.cover_url)
    embed.set_footer(text=f"Streak: {streak[0]} · Best: {streak[1]}")
    return embed


class AnswerButton(discord.ui.Button):
    def __init__(self, media_id: int, label: str, row: int):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, row=row)
        self.media_id = media_id

    async def callback(self, interaction: discord.Interaction):
        await self.view.handle_answer(interaction, self)


class NextButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Next question", emoji="▶️", style=discord.ButtonStyle.primary, row=2)

    async def callback(self, interaction: discord.Interaction):
        await self.view.next_round(interaction)


class TriviaView(discord.ui.View):
    """One round. After an answer it shows the result and a Next button on the same message."""

    def __init__(self, cog: "TriviaCog", owner_id: int, question: Question):
        super().__init__(timeout=ROUND_SECONDS)
        self.cog = cog
        self.owner_id = owner_id
        self.question = question
        self.answered = False
        self.advancing = False  # set once "Next question" has been pressed
        self.message: Optional[discord.Message] = None
        # A 2x2 grid keeps long titles readable (a single row of four gets clipped on phones).
        for index, (media_id, label) in enumerate(question.options):
            self.add_item(AnswerButton(media_id, label, row=index // 2))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                f"That's someone else's round. Start your own with {self.question.command}!",
                ephemeral=True,
            )
            return False
        return True

    def _reveal(self, chosen: Optional[AnswerButton]) -> None:
        for child in self.children:
            child.disabled = True
            if isinstance(child, AnswerButton):
                if child.media_id == self.question.answer_id:
                    child.style = discord.ButtonStyle.success
                elif child is chosen:
                    child.style = discord.ButtonStyle.danger

    async def handle_answer(self, interaction: discord.Interaction, button: AnswerButton) -> None:
        if self.answered:  # a second click that arrived before the message updated
            await interaction.response.defer()
            return
        self.answered = True
        correct = button.media_id == self.question.answer_id
        streak = self.cog.streaks.record(self.owner_id, correct)
        self._reveal(button)
        self.add_item(NextButton())
        await interaction.response.edit_message(
            embed=result_embed(self.question, correct=correct, timed_out=False, streak=streak),
            view=self,
        )
        await self.cog.save_round(self.owner_id, correct, streak[0])

    async def next_round(self, interaction: discord.Interaction) -> None:
        if self.advancing:  # a second click while the next question is still loading
            await interaction.response.defer()
            return
        self.advancing = True
        await interaction.response.defer()
        try:
            embed, view = await self.cog.new_round(self.owner_id)
        except (AniListError, TriviaUnavailable) as exc:
            self.advancing = False  # let them press it again
            await interaction.followup.send(describe_error(exc), ephemeral=True)
            return
        self.stop()
        view.message = interaction.message
        await interaction.edit_original_response(embed=embed, view=view)

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        try:
            if self.answered:  # the Next button just expires
                for child in self.children:
                    child.disabled = True
                await self.message.edit(view=self)
            else:  # unanswered: reveal the answer and break the streak
                self.answered = True
                streak = self.cog.streaks.record(self.owner_id, False)
                self._reveal(None)
                await self.message.edit(
                    embed=result_embed(self.question, correct=False, timed_out=True, streak=streak),
                    view=self,
                )
                await self.cog.save_round(self.owner_id, False, 0)
        except discord.HTTPException:
            pass


class TriviaCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.streaks = StreakTracker()

    async def save_round(self, user_id: int, correct: bool, streak: int) -> None:
        """Remember the answer. Runs after the reply is out; a failure never breaks a round."""
        try:
            await self.bot.stats.record_round(user_id, TRIVIA, correct=correct, streak=streak)
        except BotUserError as exc:
            log.warning("Could not save a trivia round for %s: %s", user_id, exc)

    async def new_round(self, owner_id: int) -> tuple[discord.Embed, TriviaView]:
        pages = list(range(1, POOL_PAGES + 1))
        random.shuffle(pages)
        for page in pages[:2]:  # a second page is only tried if the first can't make a question
            pool = await self.bot.anilist.popular_media(page)
            question = build_question(pool, random)
            if question:
                view = TriviaView(self, owner_id, question)
                return question_embed(question, self.streaks.get(owner_id)), view
        raise TriviaUnavailable("I couldn't put a question together just now. Please try again.")

    @app_commands.command(
        name="trivia", description="Guess the anime from its synopsis and build a streak"
    )
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def trivia(self, interaction: discord.Interaction):
        await interaction.response.defer()
        embed, view = await self.new_round(interaction.user.id)
        view.message = await interaction.followup.send(embed=embed, view=view, wait=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TriviaCog(bot))

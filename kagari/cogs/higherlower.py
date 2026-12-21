"""/higher-lower — two anime side by side: does the next one score higher or lower (or run longer)?

Shows come from the bot's local title list, and both the answer and the numbers on screen come
from that same list, so what you see is always what the game judges by. Each answered round is
added to the person's saved stats.
"""

import asyncio
import logging
import random
from collections.abc import Collection
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown

from kagari.anilist import AniListError
from kagari.catalog import Entry
from kagari.db import HIGHER_LOWER
from kagari.embeds import DEFAULT_COLOR, GALLERY_URL, attach_covers, display_title
from kagari.errors import BotUserError
from kagari.textutil import truncate

log = logging.getLogger(__name__)

METRICS = ("score", "episodes")
METRIC_CHOICES = [
    app_commands.Choice(name="Score", value="score"),
    app_commands.Choice(name="Episodes", value="episodes"),
]
METRIC_NOUNS = {"score": "AniList score", "episodes": "number of episodes"}
VIEW_TIMEOUT = 300  # seconds without a press
GREEN, RED = 0x57F287, 0xED4245
FORMAT_NAMES = {"TV": "TV", "MOVIE": "Movie", "OVA": "OVA", "ONA": "ONA"}
NOT_READY = (
    "I'm still building my list of anime, so I can't set up a fair game yet. "
    "Please try again in a few minutes."
)

Round = tuple[Entry, Entry]


def value_of(entry: Entry, metric: str) -> int:
    """The number being compared: score (0-100) or episodes. 0 if the show has none."""
    return (entry.score if metric == "score" else entry.episodes) or 0


def value_text(entry: Entry, metric: str) -> str:
    value = value_of(entry, metric)
    if metric == "score":
        return f"⭐ {value / 10:.1f}/10"
    return f"📺 {value:,} ep{'' if value == 1 else 's'}"


def can_play(pool: Collection[Entry], metric: str) -> bool:
    """A game needs two shows whose numbers differ."""
    return len({value_of(e, metric) for e in pool}) >= 2


def pick_right(
    pool: list[Entry], metric: str, left: Entry, used: set[int], rng: random.Random
) -> Entry:
    """The next show to guess about: not `left`, a different number, and not yet seen this run.

    When every such show has been seen, the seen list starts over (it is cleared in place).
    Raises ValueError if the pool has no show with a number different from `left`'s, which
    can_play() rules out beforehand.
    """
    target = value_of(left, metric)
    candidates = [e for e in pool if e.id != left.id and value_of(e, metric) != target]
    if not candidates:
        raise ValueError("no show with a different number")
    fresh = [e for e in candidates if e.id not in used]
    if not fresh:
        used.clear()
        used.add(left.id)
        fresh = candidates
    return rng.choice(fresh)


def title_of(entry: Entry) -> str:
    return display_title(entry.as_media()["title"])


def _facts(entry: Entry) -> str:
    parts = [FORMAT_NAMES.get(entry.format or "", entry.format), entry.year]
    return " · ".join(str(p) for p in parts if p)


def _column(entry: Entry, metric: str, *, hidden: bool, crown: bool) -> tuple[str, str]:
    name = truncate(escape_markdown(title_of(entry), as_needed=True), 240)
    if crown:
        name = f"🏆 {name}"
    lines = ["❓" if hidden else value_text(entry, metric)]
    facts = _facts(entry)
    if facts:
        lines.append(facts)
    return truncate(name, 256), "\n".join(lines)


def build_round_embeds(
    left: Entry,
    right: Entry,
    metric: str,
    *,
    state: str,
    streak: int,
    best: int,
    covers: dict[int, str],
) -> list[discord.Embed]:
    """One card with the two shows in two columns and both covers in a row under them.

    `state` is "asking" (the second show's number is hidden), "correct" or "wrong" (revealed).
    """
    asking = state == "asking"
    one, two = escape_markdown(title_of(left)), escape_markdown(title_of(right))
    noun = METRIC_NOUNS[metric]
    if asking:
        text = (
            f"Does **{truncate(two, 80)}** have a higher or lower {noun} "
            f"than **{truncate(one, 80)}**?"
        )
        color = DEFAULT_COLOR
    else:
        shown = f"{value_text(right, metric)} vs {value_text(left, metric)}"
        if state == "correct":
            text, color = f"✅ **Correct!** {truncate(two, 80)} has {shown}.", GREEN
        else:
            text = (
                f"❌ **Not quite.** {truncate(two, 80)} has {shown}.\n"
                f"Game over: you got **{streak}** in a row."
            )
            color = RED
    main = discord.Embed(
        title=f"⬆️⬇️ Higher or Lower: {metric.title()}",
        description=text,
        url=GALLERY_URL,
        color=color,
    )
    left_wins = value_of(left, metric) > value_of(right, metric)
    for entry, hidden, crown in (
        (left, False, not asking and left_wins),
        (right, asking, not asking and not left_wins),
    ):
        name, value = _column(entry, metric, hidden=hidden, crown=crown)
        main.add_field(name=name, value=value, inline=True)
    main.set_footer(text=f"🔥 Streak {streak} · Best {best} · Data from AniList")
    return attach_covers(main, [covers.get(left.id), covers.get(right.id)])


class HigherLowerView(discord.ui.View):
    """One game for one person: Higher / Lower while a show is being guessed, then Next (after a
    right answer) or Play again (after a wrong one). All presses go through one lock, so two
    quick presses can't answer the same round twice."""

    def __init__(
        self,
        anilist,
        stats,
        owner_id: int,
        pool: list[Entry],
        metric: str,
        *,
        best: int = 0,
        rng: Optional[random.Random] = None,
    ):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.anilist = anilist
        self.stats = stats
        self.owner_id = owner_id
        self.pool = pool
        self.metric = metric
        self.rng = rng or random.Random()
        self.best = best
        self.streak = 0
        self.state = "asking"
        self.used: set[int] = set()
        self.covers: dict[int, str] = {}
        self._asked_for_covers: set[int] = set()
        self.lock = asyncio.Lock()
        self.message: Optional[discord.Message] = None
        first = self.rng.choice(pool)
        self.left = first
        self.right = pick_right(pool, metric, first, self.used, self.rng)
        self.next_right: Optional[Entry] = None
        self.used.update((self.left.id, self.right.id))
        self._sync()

    # ---- what is shown

    def embeds(self) -> list[discord.Embed]:
        return build_round_embeds(
            self.left,
            self.right,
            self.metric,
            state=self.state,
            streak=self.streak,
            best=self.best,
            covers=self.covers,
        )

    def payload(self) -> dict[str, Any]:
        return {"embeds": self.embeds(), "view": self}

    def _sync(self) -> None:
        self.clear_items()
        if self.state == "asking":
            self.add_item(self.higher)
            self.add_item(self.lower)
        else:
            self.next_button.label = "Next" if self.state == "correct" else "Play again"
            self.next_button.emoji = "➡️" if self.state == "correct" else "🔁"
            self.add_item(self.next_button)

    async def load_covers(self, *entries: Entry) -> None:
        """Fetch the covers not yet known. The game works without them (one try per show)."""
        wanted = [e.id for e in entries if e.id not in self.covers]
        wanted = [i for i in wanted if i not in self._asked_for_covers]
        if not wanted:
            return
        self._asked_for_covers.update(wanted)
        try:
            found = await self.anilist.get_media_by_ids(wanted)
        except AniListError as exc:
            log.warning("Could not load covers for higher-lower: %s", exc)
            return
        for media_id, media in found.items():
            url = (media.get("coverImage") or {}).get("large")
            if isinstance(url, str) and url:
                self.covers[media_id] = url

    async def save_round(self, correct: bool) -> None:
        """Remember the answer. Runs after the reply is out; a failure never breaks a game."""
        try:
            await self.stats.record_round(
                self.owner_id, HIGHER_LOWER, correct=correct, streak=self.streak if correct else 0
            )
        except BotUserError as exc:
            log.warning("Could not save a higher-lower round for %s: %s", self.owner_id, exc)

    # ---- interaction

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This game belongs to whoever ran /higher-lower. Run it yourself to play!",
                ephemeral=True,
            )
            return False
        return True

    async def answer(self, interaction: discord.Interaction, guess_higher: bool) -> None:
        async with self.lock:
            if self.state != "asking":  # a second press on a round that is already answered
                await interaction.response.defer()
                return
            higher = value_of(self.right, self.metric) > value_of(self.left, self.metric)
            correct = higher == guess_higher
            if correct:
                self.streak += 1
                self.best = max(self.best, self.streak)
            self.state = "correct" if correct else "wrong"
            self._sync()
            await interaction.response.edit_message(**self.payload())
            await self.save_round(correct)
            if correct:  # get the next show ready now, so pressing Next is quick
                self.next_right = pick_right(
                    self.pool, self.metric, self.right, self.used, self.rng
                )
                self.used.add(self.next_right.id)
                await self.load_covers(self.next_right)

    async def advance(self, interaction: discord.Interaction) -> None:
        """Next (after a right answer) or Play again (after a wrong one)."""
        async with self.lock:
            if self.state == "asking":  # already moved on by an earlier press
                await interaction.response.defer()
                return
            await interaction.response.defer()
            if self.state == "correct":
                if self.next_right is None:  # the preparation after the answer did not finish
                    self.next_right = pick_right(
                        self.pool, self.metric, self.right, self.used, self.rng
                    )
                    self.used.add(self.next_right.id)
                self.left, self.right = self.right, self.next_right
            else:  # Play again: a new pair and a streak of 0
                self.streak = 0
                self.used.clear()
                self.left = self.rng.choice(self.pool)
                self.right = pick_right(self.pool, self.metric, self.left, self.used, self.rng)
                self.used.update((self.left.id, self.right.id))
            self.next_right = None
            self.state = "asking"
            await self.load_covers(self.left, self.right)
            self._sync()
            await interaction.edit_original_response(**self.payload())

    @discord.ui.button(label="Higher", emoji="⬆️", style=discord.ButtonStyle.success)
    async def higher(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.answer(interaction, True)

    @discord.ui.button(label="Lower", emoji="⬇️", style=discord.ButtonStyle.danger)
    async def lower(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.answer(interaction, False)

    @discord.ui.button(label="Next", emoji="➡️", style=discord.ButtonStyle.primary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.advance(interaction)

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


class HigherLowerCog(commands.Cog):
    def __init__(self, bot, rng: Optional[random.Random] = None):
        self.bot = bot
        self.rng = rng or random.Random()

    @app_commands.command(
        name="higher-lower",
        description="Guess if the next anime has a higher or lower score (or more episodes)",
    )
    @app_commands.describe(metric="What to compare: score (default) or number of episodes")
    @app_commands.choices(metric=METRIC_CHOICES)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def higher_lower(self, interaction: discord.Interaction, metric: Optional[str] = None):
        metric = metric if metric in METRICS else "score"
        catalog = self.bot.catalog
        pool = catalog.comparable(metric) if catalog.ready_for_random else []
        if not (catalog.ready_for_random and can_play(pool, metric)):
            await interaction.response.send_message(NOT_READY, ephemeral=True)
            return
        await interaction.response.defer()
        best = 0
        try:
            stats = await self.bot.stats.get(interaction.user.id, HIGHER_LOWER)
            best = stats.best_streak if stats else 0
        except BotUserError as exc:
            log.warning("Could not read higher-lower stats for %s: %s", interaction.user.id, exc)
        view = HigherLowerView(
            self.bot.anilist,
            self.bot.stats,
            interaction.user.id,
            pool,
            metric,
            best=best,
            rng=self.rng,
        )
        await view.load_covers(view.left, view.right)
        view.message = await interaction.followup.send(**view.payload(), wait=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(HigherLowerCog(bot))

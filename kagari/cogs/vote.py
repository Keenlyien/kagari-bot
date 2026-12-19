"""/vote — a quick "what should we watch?" poll: one button per show, one changeable vote each.

The box for the titles suggests shows (from the same title list as /anime) for the title being
typed after the last comma; the text as typed is always offered too.

Nothing is saved: a vote lives in memory until it ends (End vote button or the timer, at most 24
hours). If the bot restarts while a vote is open, its buttons stop working. The command does not
use AniList, so it costs nothing and has no rate limits.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown

from kagari.catalog import normalize
from kagari.cogs.lookup import MIN_AUTOCOMPLETE_CHARS, MIN_AUTOCOMPLETE_DIGITS
from kagari.embeds import DEFAULT_COLOR, display_title
from kagari.textutil import truncate

log = logging.getLogger(__name__)

MIN_OPTIONS, MAX_OPTIONS = 2, 5  # five buttons fill one row; End vote gets the row below
MAX_NAME = 80  # Discord's limit for a button label is 80 characters
LABEL_NAME = 60  # the name part of a button label; the vote count follows it
DEFAULT_MINUTES, MAX_MINUTES = 60, 1440
BAR_WIDTH = 10
CLOSED_COLOR = 0x57F287
NO_MENTIONS = discord.AllowedMentions.none()

MAX_CHOICE_VALUE = 100  # Discord's limit for the text an autocomplete choice puts in the box
MAX_CHOICES = 25

ENDED = "This vote has already ended."
ONLY_STARTER = "Only the person who started this vote can end it."


class VoteInputError(ValueError):
    """The typed list of shows can't be used. The message is meant to be shown as-is."""


def parse_options(text: str) -> list[str]:
    """Split "A, B, C" into 2-5 different names (case is ignored when comparing)."""
    names: list[str] = []
    seen: set[str] = set()
    for part in text.split(","):
        name = " ".join(part.split())
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)
    if len(names) < MIN_OPTIONS:
        raise VoteInputError(
            "I need at least two different shows, separated by commas. "
            "For example: `/vote Frieren, Mushishi, Cowboy Bebop`"
        )
    if len(names) > MAX_OPTIONS:
        raise VoteInputError(f"A vote can have at most {MAX_OPTIONS} shows.")
    too_long = next((n for n in names if len(n) > MAX_NAME), None)
    if too_long:
        raise VoteInputError(
            f"Each title can be at most {MAX_NAME} characters. "
            f"“{truncate(too_long, 40)}” is {len(too_long)}."
        )
    return names


def split_current(current: str) -> tuple[list[str], str]:
    """The box's text as (titles already finished, the title being typed now)."""
    head, comma, tail = current.rpartition(",")
    typed = " ".join(tail.split())
    if not comma:
        return [], typed
    previous = [" ".join(part.split()) for part in head.split(",")]
    return [part for part in previous if part], typed


def suggestion_choices(
    previous: list[str], typed: str, found: list[tuple[str, Optional[int]]]
) -> list[app_commands.Choice[str]]:
    """What the box offers: the text as typed first, then matching titles.

    Picking a choice puts the finished titles plus that choice in the box, so the rest of the list
    is never lost. A choice that would not fit Discord's 100 characters, or a title too long for
    a button, is left out; typing the list by hand always works.
    """
    prefix = "".join(f"{name}, " for name in previous)
    taken = {name.casefold() for name in previous}
    choices: list[app_commands.Choice[str]] = []

    def add(label: str, title: str) -> None:
        value = prefix + title
        if len(value) <= MAX_CHOICE_VALUE and len(choices) < MAX_CHOICES:
            choices.append(app_commands.Choice(name=truncate(label, 100), value=value))

    if typed and len(typed) <= MAX_NAME:
        add(f"✏️ Use “{truncate(typed, 80)}” as typed", typed)
        taken.add(typed.casefold())
    for title, year in found:
        if len(title) > MAX_NAME or title.casefold() in taken:
            continue
        taken.add(title.casefold())
        add(f"{title} ({year})" if year else title, title)
    return choices


def tally(names: list[str], votes: dict[int, int]) -> list[int]:
    """Votes per show, in the same order as `names`."""
    counts = [0] * len(names)
    for choice in votes.values():
        counts[choice] += 1
    return counts


def leaders(counts: list[int]) -> list[int]:
    """Positions of the show(s) with the most votes. Empty when nobody voted."""
    top = max(counts, default=0)
    return [i for i, count in enumerate(counts) if top and count == top]


def plural(count: int) -> str:
    return f"{count} vote{'' if count == 1 else 's'}"


def join_names(names: list[str]) -> str:
    bold = [f"**{escape_markdown(n)}**" for n in names]
    return bold[0] if len(bold) == 1 else ", ".join(bold[:-1]) + " and " + bold[-1]


def result_text(names: list[str], counts: list[int]) -> str:
    """The announcement: the winner, a tie, or that nobody voted."""
    winners = leaders(counts)
    if not winners:
        return "😴 Nobody voted, so there's no winner."
    if len(winners) == 1:
        winner = winners[0]
        return f"🏆 {join_names([names[winner]])} wins the vote with {plural(counts[winner])}!"
    tied = join_names([names[i] for i in winners])
    return f"🤝 It's a tie between {tied} with {plural(counts[winners[0]])} each!"


def bar(count: int, total: int) -> str:
    filled = round(BAR_WIDTH * count / total) if total else 0
    return "█" * filled + "░" * (BAR_WIDTH - filled)


def build_vote_embed(
    names: list[str],
    counts: list[int],
    *,
    starter: str,
    closes_at: int,
    closed: bool = False,
) -> discord.Embed:
    """The poll card: each show with a bar, its votes and its share of all votes."""
    total = sum(counts)
    winners = set(leaders(counts)) if closed else set()
    lines = []
    for i, (name, count) in enumerate(zip(names, counts, strict=True)):
        crown = " 🏆" if i in winners else ""
        share = f" ({round(100 * count / total)}%)" if total else ""
        title = f"**{i + 1}. {escape_markdown(name)}**{crown}"
        lines.append(f"{title}\n{bar(count, total)} {plural(count)}{share}")
    when = "Closed" if closed else f"Closes <t:{closes_at}:R>"
    description = "\n\n".join(lines) + f"\n\n⏳ {when} · Started by {escape_markdown(starter)}"
    embed = discord.Embed(
        title="🗳️ Vote closed" if closed else "🗳️ What should we watch?",
        description=description,
        color=CLOSED_COLOR if closed else DEFAULT_COLOR,
    )
    embed.set_footer(text=f"{plural(total)} cast" if closed else "Tap a show to vote")
    return embed


class VoteButton(discord.ui.Button):
    def __init__(self, index: int, label: str):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, row=0)
        self.index = index

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.cast(interaction, self.index)


class VoteView(discord.ui.View):
    """One open vote. All presses go through one lock, so quick presses can't be lost or counted
    twice, and nothing can be counted after the vote has closed.

    The view has no timeout of its own: Discord restarts a view's timeout on every press, which
    would stretch the vote. The vote's own timer (`start`) ends it at the chosen time.
    """

    def __init__(
        self,
        names: list[str],
        owner_id: int,
        starter: str,
        minutes: int,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ):
        super().__init__(timeout=None)
        self.names = names
        self.owner_id = owner_id
        self.starter = starter
        self.duration = minutes * 60
        self.closes_at = int(clock() + self.duration)
        self.sleep = sleep
        self.votes: dict[int, int] = {}
        self.closed = False
        self.lock = asyncio.Lock()
        self.message: Optional[discord.Message] = None
        self.channel: Any = None
        self.timer: Optional[asyncio.Task] = None
        self.buttons = [VoteButton(i, "") for i in range(len(names))]
        for button in self.buttons:
            self.add_item(button)
        self._label_buttons()

    # ---- what is shown

    def counts(self) -> list[int]:
        return tally(self.names, self.votes)

    def embed(self) -> discord.Embed:
        return build_vote_embed(
            self.names,
            self.counts(),
            starter=self.starter,
            closes_at=self.closes_at,
            closed=self.closed,
        )

    def payload(self) -> dict[str, Any]:
        return {"embeds": [self.embed()], "view": self}

    def _label_buttons(self) -> None:
        for button, name, count in zip(self.buttons, self.names, self.counts(), strict=True):
            button.label = f"{truncate(name, LABEL_NAME)} · {count}"

    # ---- voting

    async def cast(self, interaction: discord.Interaction, index: int) -> None:
        async with self.lock:
            if self.closed:
                await interaction.response.send_message(ENDED, ephemeral=True)
                return
            user = interaction.user.id
            before = self.votes.get(user)
            name = escape_markdown(self.names[index])
            if before == index:  # the same show again takes the vote back
                del self.votes[user]
                note = f"Your vote for **{name}** was removed."
            else:
                self.votes[user] = index
                if before is None:
                    note = f"You voted for **{name}**."
                else:
                    old = escape_markdown(self.names[before])
                    note = f"You moved your vote from **{old}** to **{name}**."
            self._label_buttons()
            await interaction.response.edit_message(**self.payload())
            await interaction.followup.send(note, ephemeral=True, allowed_mentions=NO_MENTIONS)

    @discord.ui.button(label="End vote", emoji="🛑", style=discord.ButtonStyle.danger, row=1)
    async def end_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(ONLY_STARTER, ephemeral=True)
            return
        await self.close(interaction)

    # ---- ending

    def start(self, message: discord.Message, channel: Any) -> None:
        """Called once the poll is posted: remember where it is and start the clock."""
        self.message = message
        self.channel = channel
        self.timer = asyncio.create_task(self._run_timer())

    async def _run_timer(self) -> None:
        await self.sleep(self.duration)
        await self.close()

    async def close(self, interaction: Optional[discord.Interaction] = None) -> None:
        """End the vote: show the final card without buttons, then announce the result.

        With an `interaction` (the End vote press) the card is edited as that press's reply.
        Without one (the timer) it is edited as an ordinary channel message, because the slash
        command's own reply link stops working 15 minutes after the command.
        """
        async with self.lock:
            if self.closed:
                if interaction is not None:
                    await interaction.response.send_message(ENDED, ephemeral=True)
                return
            self.closed = True
            self.stop()
            if self.timer is not None and self.timer is not asyncio.current_task():
                self.timer.cancel()
            final = {"embeds": [self.embed()], "view": None}
            text = result_text(self.names, self.counts())
            try:
                if interaction is not None:
                    await interaction.response.edit_message(**final)
                    await interaction.followup.send(text, allowed_mentions=NO_MENTIONS)
                else:
                    await self._edit_posted(final)
                    await self._announce(text)
            except discord.HTTPException as exc:
                log.warning("Could not post the result of a vote: %s", exc)

    async def _edit_posted(self, payload: dict[str, Any]) -> None:
        if self.message is None:
            return
        if self.channel is not None:
            await self.channel.get_partial_message(self.message.id).edit(**payload)
        else:
            await self.message.edit(**payload)

    async def _announce(self, text: str) -> None:
        if self.channel is not None:
            await self.channel.send(text, allowed_mentions=NO_MENTIONS)


class VoteCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.views: set[VoteView] = set()

    async def cog_unload(self) -> None:
        for view in list(self.views):
            if view.timer is not None:
                view.timer.cancel()
        self.views.clear()

    @app_commands.command(
        name="vote",
        description="Start a quick vote: what should we watch? One button per show",
    )
    @app_commands.describe(
        shows="2 to 5 titles separated by commas, e.g. Frieren, Mushishi, Cowboy Bebop",
        minutes=f"Minutes the vote stays open (up to 24 h). Default {DEFAULT_MINUTES}",
    )
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def vote(
        self,
        interaction: discord.Interaction,
        shows: app_commands.Range[str, 1, 500],
        minutes: Optional[app_commands.Range[int, 1, MAX_MINUTES]] = None,
    ):
        try:
            names = parse_options(shows)
        except VoteInputError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        view = VoteView(
            names,
            interaction.user.id,
            interaction.user.display_name,
            minutes or DEFAULT_MINUTES,
        )
        await interaction.response.send_message(**view.payload(), allowed_mentions=NO_MENTIONS)
        message = await interaction.original_response()
        view.start(message, interaction.channel)
        self.views.add(view)
        view.timer.add_done_callback(lambda _: self.views.discard(view))

    @vote.autocomplete("shows")
    async def shows_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Title suggestions for the title being typed after the last comma."""
        previous, typed = split_current(current)
        minimum = MIN_AUTOCOMPLETE_DIGITS if normalize(typed).isdigit() else MIN_AUTOCOMPLETE_CHARS
        if len(typed) < minimum or len(previous) >= MAX_OPTIONS:
            return []
        lookup = self.bot.get_cog("LookupCog")  # the title suggester lives in /anime's cog
        media = await lookup.find_media(typed) if lookup is not None else []
        found = [
            (display_title(m.get("title")), m.get("seasonYear"))
            for m in media
            if isinstance(m.get("id"), int)
        ]
        return suggestion_choices(previous, typed, found)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VoteCog(bot))

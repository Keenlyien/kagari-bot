"""/vote — a quick "what should we watch?" poll: one button per show, one changeable vote each.

The five title boxes (the first two required) each suggest shows (from the same title list as
/anime) for their own title, leaving out the shows already typed in the other boxes. Text typed by
hand is always accepted as it is.

Nothing is saved: a vote lives in memory until it ends (End vote button or the timer, at most 24
hours). If the bot restarts while a vote is open, its buttons stop working. Voting itself does not
use AniList. Only when the vote ends is AniList asked, once per winning show, for the winner's card.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown

from kagari.anilist import AniListNotFound
from kagari.catalog import normalize
from kagari.cogs.lookup import resolve_media, too_short
from kagari.embeds import DEFAULT_COLOR, build_media_embed, display_title
from kagari.textutil import truncate

log = logging.getLogger(__name__)

MIN_OPTIONS = 2
MAX_NAME = 100  # Discord's limit for a suggestion's text; the buttons cut it shorter
LABEL_NAME = 60  # the name part of a button label; the vote count follows it
DEFAULT_MINUTES, MAX_MINUTES = 60, 1440
BAR_WIDTH = 10
CLOSED_COLOR = 0x57F287
NO_MENTIONS = discord.AllowedMentions.none()

# five boxes because five buttons fill one row; End vote gets the row below
TITLE_BOXES = ("title1", "title2", "title3", "title4", "title5")
MAX_CHOICES = 25  # Discord's limit for the choices an autocomplete can offer
CARD_TIMEOUT = 8.0  # seconds to wait for the winner's card; the result is announced without it
EMBEDS_TOTAL = 6000  # Discord's limit for the text of all embeds in one message

ENDED = "This vote has already ended."
ONLY_STARTER = "Only the person who started this vote can end it."


class VoteInputError(ValueError):
    """The typed list of shows can't be used. The message is meant to be shown as-is."""


def clean_titles(titles: Iterable[Optional[str]]) -> list[str]:
    """The filled-in title boxes as 2-5 different names (case is ignored when comparing)."""
    names: list[str] = []
    seen: set[str] = set()
    for title in titles:
        name = " ".join((title or "").split())
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)
    if len(names) < MIN_OPTIONS:
        raise VoteInputError(
            "I need at least two different shows. "
            "For example: `/vote title1: Frieren title2: Mushishi`"
        )
    return names


def other_titles(interaction: discord.Interaction) -> set[str]:
    """What is typed in the title boxes other than the one being filled in (lower case)."""
    data = interaction.data if isinstance(interaction.data, dict) else {}
    taken: set[str] = set()
    for option in data.get("options") or []:
        if not isinstance(option, dict) or option.get("focused"):
            continue
        value = option.get("value")
        if option.get("name") in TITLE_BOXES and isinstance(value, str):
            taken.add(" ".join(value.split()).casefold())
    return taken


def title_choices(titles: list[str], taken: set[str]) -> list[app_commands.Choice[str]]:
    """The matching titles as choices, leaving out repeats and titles already in another box.

    A choice's name and value are the same text, so the box shows what is sent. A title longer
    than Discord allows is cut short with "…" instead of being left out.
    """
    seen = set(taken)
    choices: list[app_commands.Choice[str]] = []
    for title in titles:
        title = truncate(title, MAX_NAME)
        if title.casefold() in seen:
            continue
        seen.add(title.casefold())
        choices.append(app_commands.Choice(name=title, value=title))
        if len(choices) == MAX_CHOICES:
            break
    return choices


def fit_embeds(embeds: list[discord.Embed]) -> list[discord.Embed]:
    """The first cards that together stay within Discord's limit for one message."""
    kept: list[discord.Embed] = []
    used = 0
    for embed in embeds:
        used += len(embed)
        if used > EMBEDS_TOTAL:
            break
        kept.append(embed)
    return kept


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
        cards: Optional[Callable[[list[str]], Awaitable[list[discord.Embed]]]] = None,
    ):
        super().__init__(timeout=None)
        self.cards = cards  # makes the anime cards of the winning show(s); None means no cards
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
                else:
                    await self._edit_posted(final)
            except discord.HTTPException as exc:
                log.warning("Could not post the result of a vote: %s", exc)
                return
        # The final card is already up. The winner's card comes from AniList, so it is fetched
        # outside the lock (a late button press just hears that the vote has ended).
        cards = await self._winner_cards()
        try:
            if interaction is not None:
                await self._post_result(interaction.followup.send, text, cards)
            else:
                await self._announce(text, cards)
        except discord.HTTPException as exc:
            log.warning("Could not post the result of a vote: %s", exc)

    async def _winner_cards(self) -> list[discord.Embed]:
        """An anime card for each winning show. Empty when nobody voted or no card can be had.

        Never raises: the announcement matters more than the card.
        """
        winners = leaders(self.counts())
        if self.cards is None or not winners:
            return []
        try:
            embeds = await asyncio.wait_for(
                self.cards([self.names[i] for i in winners]), CARD_TIMEOUT
            )
        except Exception as exc:
            log.warning("Could not get the winner's card: %s: %s", type(exc).__name__, exc)
            return []
        return fit_embeds(embeds)

    @staticmethod
    async def _post_result(
        send: Callable[..., Awaitable[Any]], text: str, cards: list[discord.Embed]
    ):
        """Send the announcement with the cards; if Discord refuses the cards, without them."""
        if cards:
            try:
                await send(text, embeds=cards, allowed_mentions=NO_MENTIONS)
                return
            except discord.HTTPException as exc:
                log.warning("Could not post the winner's card: %s", exc)
        await send(text, allowed_mentions=NO_MENTIONS)

    async def _edit_posted(self, payload: dict[str, Any]) -> None:
        if self.message is None:
            return
        if self.channel is not None:
            await self.channel.get_partial_message(self.message.id).edit(**payload)
        else:
            await self.message.edit(**payload)

    async def _announce(self, text: str, cards: list[discord.Embed]) -> None:
        if self.channel is not None:
            await self._post_result(self.channel.send, text, cards)


class VoteCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.views: set[VoteView] = set()

    async def find_show(self, name: str) -> Optional[dict[str, Any]]:
        """The anime a vote title stands for, or None. Adult-only shows count as not found.

        A title from the suggestions is found exactly in the bot's own title list. Anything else
        (typed by hand, or cut short with "…") is searched on AniList, like /anime does.
        """
        query = name.removesuffix("…").strip()
        if not query:
            return None
        wanted = normalize(query)
        for entry in self.bot.catalog.search(query, limit=5):
            titles = (entry.romaji, entry.english, *entry.synonyms)
            if any(t and normalize(t) == wanted for t in titles):
                query = f"id:{entry.id}"
                break
        try:
            return await resolve_media(self.bot.anilist, query)
        except AniListNotFound:
            return None

    async def winner_cards(self, names: list[str]) -> list[discord.Embed]:
        """The /anime card (without buttons) of each named show. Unknown shows are skipped."""
        found = await asyncio.gather(*(self.find_show(n) for n in names), return_exceptions=True)
        cards: list[discord.Embed] = []
        seen: set[int] = set()
        for name, media in zip(names, found, strict=True):
            if isinstance(media, BaseException):
                log.warning("Could not look up %r for the winner's card: %s", name, media)
            elif media and media.get("id") not in seen:
                seen.add(media.get("id"))
                cards.append(build_media_embed(media))
        return cards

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
        title1="First show (suggestions appear as you type)",
        title2="Second show",
        title3="Third show (optional)",
        title4="Fourth show (optional)",
        title5="Fifth show (optional)",
        minutes=f"Minutes the vote stays open (up to 24 h). Default {DEFAULT_MINUTES}",
    )
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def vote(
        self,
        interaction: discord.Interaction,
        title1: app_commands.Range[str, 1, MAX_NAME],
        title2: app_commands.Range[str, 1, MAX_NAME],
        title3: Optional[app_commands.Range[str, 1, MAX_NAME]] = None,
        title4: Optional[app_commands.Range[str, 1, MAX_NAME]] = None,
        title5: Optional[app_commands.Range[str, 1, MAX_NAME]] = None,
        minutes: Optional[app_commands.Range[int, 1, MAX_MINUTES]] = None,
    ):
        try:
            names = clean_titles([title1, title2, title3, title4, title5])
        except VoteInputError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        view = VoteView(
            names,
            interaction.user.id,
            interaction.user.display_name,
            minutes or DEFAULT_MINUTES,
            cards=self.winner_cards,
        )
        await interaction.response.send_message(**view.payload(), allowed_mentions=NO_MENTIONS)
        message = await interaction.original_response()
        view.start(message, interaction.channel)
        self.views.add(view)
        view.timer.add_done_callback(lambda _: self.views.discard(view))

    @vote.autocomplete("title1")
    @vote.autocomplete("title2")
    @vote.autocomplete("title3")
    @vote.autocomplete("title4")
    @vote.autocomplete("title5")
    async def title_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Title suggestions for the box being filled in, leaving out the other boxes' titles."""
        typed = " ".join(current.split())
        lookup = self.bot.get_cog("LookupCog")  # the title suggester lives in /anime's cog
        if lookup is None:
            return []
        if not typed:  # nothing typed yet: popular shows to pick from, like every other title box
            media = lookup.popular_media()
        elif too_short(typed):
            return []
        else:
            media = await lookup.find_media(typed)
        titles = [display_title(m.get("title")) for m in media if isinstance(m.get("id"), int)]
        return title_choices(titles, other_titles(interaction))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VoteCog(bot))

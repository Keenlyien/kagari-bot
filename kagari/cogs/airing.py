"""/airing — what is airing today, tomorrow, or in the next 7 days, shown as cards."""

from datetime import datetime, time, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands

from kagari.embeds import FORMAT_LABELS, display_title, parse_color
from kagari.textutil import truncate

DAY_CHOICES = [
    app_commands.Choice(name="Today", value="today"),
    app_commands.Choice(name="Tomorrow", value="tomorrow"),
    app_commands.Choice(name="Next 7 days", value="week"),
]
MAX_PAGES = {"today": 3, "tomorrow": 3, "week": 8}  # AniList pages of 50 episodes
MAX_SHOWN = {"today": 25, "tomorrow": 25, "week": 30}
CARDS_PER_PAGE = 5  # one embed per card; Discord allows 10 embeds per message
VIEW_TIMEOUT = 600  # seconds; shorter than the 15 minutes Discord allows for editing the message
# The "next 7 days" window starts on a 10-minute boundary, so repeated requests share one
# cached answer (the cache keeps airing data for 10 minutes). Without this the start would
# move every second and nothing could be reused.
WEEK_BUCKET_SECONDS = 600

Entry = dict[str, Any]


def airing_window(which: str, now: datetime, tz: ZoneInfo) -> tuple[int, int]:
    """Start and end (unix seconds, end exclusive) for 'today', 'tomorrow' or 'week'."""
    local_date = now.astimezone(tz).date()

    def midnight(day):
        # Built from the local date, so a 23- or 25-hour day around a clock change is handled.
        return datetime.combine(day, time.min, tzinfo=tz)

    if which == "tomorrow":
        start = midnight(local_date + timedelta(days=1))
        end = midnight(local_date + timedelta(days=2))
    elif which == "week":
        bucket = int(now.timestamp()) // WEEK_BUCKET_SECONDS * WEEK_BUCKET_SECONDS
        return bucket, bucket + 7 * 86400
    else:
        start = midnight(local_date)
        end = midnight(local_date + timedelta(days=1))
    return int(start.timestamp()), int(end.timestamp())


def pick_entries(entries: list[Entry], limit: int) -> list[Entry]:
    """The most popular `limit` episodes, shown in airing order."""
    ranked = sorted(entries, key=lambda e: -((e["media"].get("popularity")) or 0))[:limit]
    return sorted(ranked, key=lambda e: e["airingAt"])


def build_card(entry: Entry, *, with_date: bool) -> discord.Embed:
    """One episode as a card: cover, title, episode number, time, score and genres."""
    media = entry["media"]
    cover = media.get("coverImage") or {}
    airing_at = int(entry["airingAt"])
    embed = discord.Embed(
        title=truncate(display_title(media.get("title")), 256),
        url=media.get("siteUrl") or None,
        color=parse_color(cover.get("color")),
    )
    if cover.get("large"):
        embed.set_thumbnail(url=cover["large"])

    # Discord shows these timestamps in each viewer's own timezone.
    when = f"<t:{airing_at}:f>" if with_date else f"<t:{airing_at}:t>"
    episode = f"Episode **{entry.get('episode') or '?'}**"  # AniList can send null
    if media.get("episodes"):
        episode += f" of {media['episodes']}"
    fmt = media.get("format")
    if fmt:
        episode += f" · {FORMAT_LABELS.get(fmt, fmt.replace('_', ' ').title())}"
    lines = [f"🕒 {when} · <t:{airing_at}:R>", f"📺 {episode}"]

    extras = []
    if media.get("averageScore"):
        extras.append(f"⭐ {media['averageScore'] / 10:.1f}/10")
    genres = [g for g in (media.get("genres") or []) if g][:3]
    if genres:
        extras.append(", ".join(genres))
    if extras:
        lines.append(" · ".join(extras))
    embed.description = "\n".join(lines)
    return embed


def page_count(total: int) -> int:
    return max(1, -(-total // CARDS_PER_PAGE))


class AiringView(discord.ui.View):
    """The cards, a page at a time, with Previous / Next buttons for the person who asked."""

    def __init__(
        self,
        owner_id: int,
        entries: list[Entry],
        *,
        label: str,
        found: int,
        truncated: bool,
        tz_name: str,
        with_date: bool,
    ):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.owner_id = owner_id
        self.entries = entries
        self.label = label
        self.found = found
        self.truncated = truncated
        self.tz_name = tz_name
        self.with_date = with_date
        self.page = 0
        self.pages = page_count(len(entries))
        self.message: Optional[discord.Message] = None
        self._sync_buttons()

    # ---- what is shown

    def content(self) -> str:
        note = f"Showing the {len(self.entries)} most popular of {self.found} episodes."
        if self.truncated:
            note += " The list was cut off, so some are missing."
        return (
            f"📅 **Airing {self.label}** · page {self.page + 1}/{self.pages}\n"
            f"-# {note} Japanese broadcast times, shown in your local time. "
            f"Day boundaries: {self.tz_name}. Data from AniList."
        )

    def embeds(self) -> list[discord.Embed]:
        start = self.page * CARDS_PER_PAGE
        chunk = self.entries[start : start + CARDS_PER_PAGE]
        return [build_card(e, with_date=self.with_date) for e in chunk]

    def payload(self) -> dict[str, Any]:
        return {"content": self.content(), "embeds": self.embeds(), "view": self}

    def _sync_buttons(self) -> None:
        self.previous_page.disabled = self.page <= 0
        self.next_page.disabled = self.page >= self.pages - 1
        self.indicator.label = f"{self.page + 1} / {self.pages}"

    # ---- interaction

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "These buttons belong to whoever ran /airing. Run it yourself to page through!",
                ephemeral=True,
            )
            return False
        return True

    async def _go(self, interaction: discord.Interaction, step: int) -> None:
        self.page = min(max(self.page + step, 0), self.pages - 1)
        self._sync_buttons()
        await interaction.response.edit_message(**self.payload())

    @discord.ui.button(label="Previous", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, -1)

    @discord.ui.button(label="1 / 1", style=discord.ButtonStyle.secondary, disabled=True)
    async def indicator(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()  # disabled, so never pressed; here for completeness

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.primary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, 1)

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass


def empty_message(label: str, tz_name: str) -> str:
    return (
        f"📅 **Airing {label}**\nNothing found airing in that window.\n"
        f"-# Day boundaries: {tz_name}. Data from AniList."
    )


class AiringCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    def _now(self) -> datetime:
        return datetime.now(self.bot.settings.timezone)

    @app_commands.command(
        name="airing", description="See which anime episodes air today, tomorrow or this week"
    )
    @app_commands.describe(day="Which period to show")
    @app_commands.choices(day=DAY_CHOICES)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def airing(self, interaction: discord.Interaction, day: Optional[str] = "today"):
        await interaction.response.defer()
        which = day if day in MAX_PAGES else "today"
        tz = self.bot.settings.timezone
        now = self._now()
        start, end = airing_window(which, now, tz)
        entries, truncated = await self.bot.anilist.airing(start, end, max_pages=MAX_PAGES[which])

        if which == "week":
            label = "in the next 7 days"
        else:
            local_day = now.astimezone(tz).date() + timedelta(days=1 if which == "tomorrow" else 0)
            label = f"{which} ({local_day.strftime('%a, %b')} {local_day.day})"

        if not entries:
            await interaction.followup.send(empty_message(label, str(tz)))
            return

        view = AiringView(
            interaction.user.id,
            pick_entries(entries, MAX_SHOWN[which]),
            label=label,
            found=len(entries),
            truncated=truncated,
            tz_name=str(tz),
            with_date=(which == "week"),
        )
        payload = view.payload()
        if view.pages == 1:
            payload.pop("view")  # nothing to page through, so no buttons
        view.message = await interaction.followup.send(**payload, wait=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AiringCog(bot))

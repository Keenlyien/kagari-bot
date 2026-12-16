"""/compare — two anime side by side in one card, with a 🏆 on the better score and popularity."""

import asyncio
import logging
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown

from kagari.anilist import AniListNotFound
from kagari.cogs.lookup import resolve_media, search_choice
from kagari.embeds import DEFAULT_COLOR, FORMAT_LABELS, STATUS_LABELS, display_title
from kagari.textutil import truncate

log = logging.getLogger(__name__)

WINNER = "🏆"
GALLERY_URL = "https://anilist.co"  # embeds sharing one link are shown as a single card

Media = dict[str, Any]


def better(mine: Optional[int], other: Optional[int]) -> bool:
    """True when `mine` is the higher of two numbers that both exist."""
    return bool(mine) and bool(other) and mine > other


def _year(media: Media) -> Optional[int]:
    year = media.get("seasonYear") or (media.get("startDate") or {}).get("year")
    return year if isinstance(year, int) and year > 0 else None


def compare_lines(media: Media, other: Media) -> list[str]:
    """One show's column. The facts where more is better get a 🏆 when this show has more."""
    score = media.get("averageScore")
    score_text = f"**{score / 10:.1f}**/10" if score else "N/A"
    if better(score, other.get("averageScore")):
        score_text += f" {WINNER}"
    popularity = media.get("popularity")
    popularity_text = f"**{popularity:,}** users" if popularity else "N/A"
    if better(popularity, other.get("popularity")):
        popularity_text += f" {WINNER}"
    lines = [f"⭐ Score: {score_text}", f"👥 Popularity: {popularity_text}"]

    fmt = media.get("format")
    show_type = FORMAT_LABELS.get(fmt, fmt.replace("_", " ").title()) if fmt else "Unknown format"
    episodes = media.get("episodes")
    episode_text = f"{episodes} ep{'' if episodes == 1 else 's'}" if episodes else "? eps"
    lines.append(f"📺 {show_type} · {episode_text}")

    status = media.get("status")
    when = [STATUS_LABELS.get(status, status.replace("_", " ").title())] if status else []
    year = _year(media)
    if year:
        when.append(str(year))
    if when:
        lines.append("🗓️ " + " · ".join(when))

    studios = [
        s["name"] for s in ((media.get("studios") or {}).get("nodes") or []) if s and s.get("name")
    ]
    if studios:
        lines.append("🎬 " + escape_markdown(truncate(", ".join(studios[:2]), 100), as_needed=True))
    genres = [g for g in (media.get("genres") or []) if g][:4]
    if genres:
        lines.append("🏷️ " + escape_markdown(", ".join(genres), as_needed=True))
    if media.get("siteUrl"):
        lines.append(f"🔗 [AniList]({media['siteUrl']})")
    return lines


def build_compare_embeds(first: Media, second: Media) -> list[discord.Embed]:
    """One card with the two shows in two columns, and both covers in a strip under them.

    Discord cannot put two cards next to each other, but it does put "inline" fields side by
    side. It also shows embeds that share the same link as one card with their pictures in a
    row, which is how the second cover gets next to the first: the second embed only holds a
    picture.
    """
    one = escape_markdown(truncate(display_title(first.get("title")), 100))
    two = escape_markdown(truncate(display_title(second.get("title")), 100))
    main = discord.Embed(title=f"⚖️ {one} vs {two}", url=GALLERY_URL, color=DEFAULT_COLOR)
    for media, other in ((first, second), (second, first)):
        main.add_field(
            name=truncate(escape_markdown(display_title(media.get("title")), as_needed=True), 256),
            value="\n".join(compare_lines(media, other)),
            inline=True,
        )
    main.set_footer(text=f"{WINNER} marks the higher value · Data from AniList")

    covers = [
        c["large"]
        for c in ((m.get("coverImage") or {} for m in (first, second)))
        if isinstance(c.get("large"), str) and c["large"]
    ]
    embeds = [main]
    if covers:
        main.set_image(url=covers[0])
    if len(covers) > 1:
        embeds.append(discord.Embed(url=GALLERY_URL).set_image(url=covers[1]))
    return embeds


class CompareCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(
        name="compare",
        description="Compare two anime: score, popularity, episodes, studio and more",
    )
    @app_commands.describe(
        first="Start typing the first title, then pick a match from the list",
        second="Start typing the second title, then pick a match from the list",
    )
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def compare(
        self,
        interaction: discord.Interaction,
        first: app_commands.Range[str, 1, 100],
        second: app_commands.Range[str, 1, 100],
    ):
        one, two = first.strip(), second.strip()
        if not one or not two:
            await interaction.response.send_message(
                "Please give me two anime titles to compare.", ephemeral=True
            )
            return
        await interaction.response.defer()

        found = await asyncio.gather(
            resolve_media(self.bot.anilist, one),
            resolve_media(self.bot.anilist, two),
            return_exceptions=True,
        )
        missing = []
        for typed, result in zip((first, second), found, strict=True):
            if isinstance(result, AniListNotFound):
                missing.append(typed)
            elif isinstance(result, BaseException):
                raise result  # AniList trouble: the bot's error handler explains it
        if missing:
            names = " and ".join(
                f"**{discord.utils.escape_mentions(escape_markdown(truncate(m, 60)))}**"
                for m in missing
            )
            await interaction.followup.send(
                f"I couldn't find an anime matching {names}. Try another spelling, "
                "or pick one of the suggestions as you type.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        media_one, media_two = found
        if media_one["id"] == media_two["id"]:
            await interaction.followup.send(
                "Those are the same anime. Pick two different ones to compare."
            )
            return
        await interaction.followup.send(
            embeds=build_compare_embeds(media_one, media_two),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _suggest(self, current: str) -> list[app_commands.Choice[str]]:
        lookup = self.bot.get_cog("LookupCog")
        if lookup is None:  # the title suggester lives in /anime's cog
            text = current.strip()
            return [search_choice(text)] if text else []
        return await lookup.suggest(current)

    @compare.autocomplete("first")
    async def first_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._suggest(current)

    @compare.autocomplete("second")
    async def second_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._suggest(current)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(CompareCog(bot))

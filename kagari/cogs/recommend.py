"""/recommend — a random anime pick, optionally filtered, with an "Another one" button."""

import asyncio
import logging
import random
from dataclasses import dataclass
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from kagari.anilist import AniListError, AniListNotFound
from kagari.embeds import build_media_embed
from kagari.errors import describe_error
from kagari.showcontrols import ShowControls

log = logging.getLogger(__name__)

# AniList's genre names, exactly as the API spells them. "Ecchi" shows can be picked at random,
# but Ecchi is not offered as a filter.
GENRES = [
    "Action",
    "Adventure",
    "Comedy",
    "Drama",
    "Fantasy",
    "Horror",
    "Mahou Shoujo",
    "Mecha",
    "Music",
    "Mystery",
    "Psychological",
    "Romance",
    "Sci-Fi",
    "Slice of Life",
    "Sports",
    "Supernatural",
    "Thriller",
]
GENRE_CHOICES = [app_commands.Choice(name=g, value=g) for g in GENRES]
POOL_PAGES = (1, 2, 3)  # fallback only: until the title list is built, picks come from the top 150
MAX_LOOKUPS = 3  # how many times to try again if a picked title has vanished from AniList


@dataclass(frozen=True)
class Filters:
    genre: Optional[str] = None
    min_score: Optional[int] = None
    max_episodes: Optional[int] = None

    def summary(self) -> str:
        parts = []
        if self.genre:
            parts.append(self.genre)
        if self.min_score:
            parts.append(f"score ≥ {self.min_score}")
        if self.max_episodes:
            parts.append(f"≤ {self.max_episodes} eps")
        return " · ".join(parts)


class RecommendView(ShowControls, discord.ui.View):
    """The pick's buttons: add it to your watchlist, ask for episode messages, roll another.

    Anyone in the channel can use them: the watchlist and Notify controls change the list of
    whoever presses them, and "Another one" changes the shared card.
    """

    def __init__(
        self,
        cog: "RecommendCog",
        filters: Filters,
        pool: list[dict],
        seen: set[int],
        media: Optional[dict] = None,
    ):
        super().__init__(timeout=180)
        self.cog = cog
        self.filters = filters
        self.pool = pool
        self.seen = seen
        self.media: dict = media or {}  # the show on the card
        self.message: Optional[discord.Message] = None
        self._lock = asyncio.Lock()  # two quick presses must not both refill the pool
        self._rebuild()

    def _rebuild(self) -> None:
        """The controls for the show on the card (a finished show has no Notify button)."""
        self.clear_items()
        self.add_controls()
        self.add_item(self.another)

    @discord.ui.button(label="Another one", emoji="🎲", style=discord.ButtonStyle.primary)
    async def another(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        async with self._lock:
            try:
                media, total = await self.cog.next_media(self.filters, self.seen, self.pool)
            except AniListError as exc:
                await interaction.followup.send(describe_error(exc), ephemeral=True)
                return
            if media is None:
                button.disabled = True
                await interaction.edit_original_response(
                    content="That's everything I found for these filters.", view=self
                )
                return
            self.seen.add(media["id"])
            self.media = media
            self._rebuild()
            await interaction.edit_original_response(
                content=None, embed=self.cog.embed_for(media, self.filters, total), view=self
            )

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class RecommendCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @staticmethod
    def embed_for(media: dict, filters: Filters, total: Optional[int] = None) -> discord.Embed:
        footer = "Data from AniList"
        if filters.summary():
            footer += f" · {filters.summary()}"
        if total:
            footer += f" · {total:,} possible {'pick' if total == 1 else 'picks'}"
        return build_media_embed(media, header="🎲 Random pick", footer=footer)

    async def next_media(
        self, filters: Filters, seen: set[int], pool: list[dict]
    ) -> tuple[Optional[dict], Optional[int]]:
        """The next pick as full AniList data, and how many titles could have been picked.

        Once the title list is built, every title that fits the filters is equally likely: it is
        a flat dice roll, not weighted by popularity. Until then (first run) the pick comes from
        the 150 most popular matches, and the second value is None. (None, ...) means nothing is
        left to show.
        """
        catalog = self.bot.catalog
        if catalog.ready_for_random:
            total = 0
            for _ in range(MAX_LOOKUPS):
                entry, total = catalog.pick(
                    genre=filters.genre,
                    min_score=filters.min_score,
                    max_episodes=filters.max_episodes,
                    exclude=seen,
                )
                if entry is None:
                    return None, total
                try:
                    return await self.bot.anilist.get_by_id(entry.id), total
                except AniListNotFound:
                    seen.add(entry.id)  # gone from AniList since the list was built
            return None, total
        if not pool:
            pool.extend(await self.fetch_pool(filters, seen))
        return (pool.pop() if pool else None), None

    async def fetch_pool(self, filters: Filters, exclude: set[int]) -> list[dict]:
        """Fallback: candidates from a random page of the most popular, skipping shown ones."""
        pages = list(POOL_PAGES)
        random.shuffle(pages)
        for page in pages:
            media = await self.bot.anilist.discover(
                genre=filters.genre,
                min_score=filters.min_score,
                max_episodes=filters.max_episodes,
                page=page,
            )
            pool = [m for m in media if m["id"] not in exclude]
            if pool:
                random.shuffle(pool)
                return pool
        return []

    @app_commands.command(
        name="recommend", description="Get a random anime pick, optionally filtered"
    )
    @app_commands.describe(
        genre="Only pick anime from this genre",
        min_score="Minimum AniList score out of 10",
        max_episodes="Max episodes, e.g. 13 for one season (unknown-length shows may be skipped)",
    )
    @app_commands.choices(genre=GENRE_CHOICES)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: i.user.id)
    async def recommend(
        self,
        interaction: discord.Interaction,
        genre: Optional[str] = None,
        min_score: Optional[app_commands.Range[int, 1, 10]] = None,
        max_episodes: Optional[app_commands.Range[int, 1, 500]] = None,
    ):
        await interaction.response.defer()
        filters = Filters(genre=genre, min_score=min_score, max_episodes=max_episodes)
        pool: list[dict] = []
        media, total = await self.next_media(filters, set(), pool)
        if media is None:
            await interaction.followup.send(
                "I couldn't find anything matching those filters. Try loosening the score "
                "or episode limit."
            )
            return
        view = RecommendView(self, filters, pool, {media["id"]}, media)
        view.message = await interaction.followup.send(
            embed=self.embed_for(media, filters, total), view=view, wait=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RecommendCog(bot))

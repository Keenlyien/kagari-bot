import asyncio
import random

import discord

from kagari.catalog import Catalog, Entry
from kagari.cogs.recommend import GENRES, Filters, RecommendCog, RecommendView
from tests.conftest import FakeResponse, make_bot, make_client, make_interaction, make_media


def page_handler(pages):
    """pages maps page number -> list of media; anything else is an empty page."""
    return lambda q, v: {"Page": {"media": pages.get(v["page"], [])}}


def make_cog(handler, settings, catalog=None, budget=25):
    client, session, _ = make_client(handler, max_per_minute=budget)
    return RecommendCog(make_bot(client, settings, catalog)), session


async def test_command_sends_a_pick_with_a_button_and_the_filters_in_the_footer(settings):
    cog, session = make_cog(
        page_handler({p: [make_media(p * 10 + i) for i in range(5)] for p in (1, 2, 3)}), settings
    )
    interaction = make_interaction()

    await cog.recommend.callback(cog, interaction, "Comedy", 7, 13)

    kwargs = interaction.followup.send.call_args.kwargs
    assert kwargs["wait"] is True
    assert isinstance(kwargs["view"], discord.ui.View)
    assert kwargs["embed"].author.name == "🎲 Random pick"
    assert kwargs["embed"].footer.text == "Data from AniList · Comedy · score ≥ 7 · ≤ 13 eps"
    assert kwargs["view"].message is interaction.followup.send.return_value
    assert session.calls[0]["variables"]["genre"] == "Comedy"
    assert session.calls[0]["variables"]["minScore"] == 69
    assert session.calls[0]["variables"]["maxEpisodes"] == 14


async def test_no_filters_means_no_filter_variables(settings):
    cog, session = make_cog(page_handler({p: [make_media(p)] for p in (1, 2, 3)}), settings)
    await cog.recommend.callback(cog, make_interaction(), None, None, None)
    assert set(session.calls[0]["variables"]) == {"page"}


async def test_empty_results_get_a_friendly_message(settings):
    cog, _ = make_cog(page_handler({}), settings)
    interaction = make_interaction()
    await cog.recommend.callback(cog, interaction, "Horror", 10, 1)
    assert "couldn't find anything" in interaction.followup.send.call_args.args[0]
    assert "view" not in interaction.followup.send.call_args.kwargs


async def test_fetch_pool_skips_empty_pages_and_seen_titles(settings):
    cog, session = make_cog(page_handler({3: [make_media(1), make_media(2)]}), settings)
    pool = await cog.fetch_pool(Filters(), {1})
    assert [m["id"] for m in pool] == [2]
    pages = [c["variables"]["page"] for c in session.calls]
    assert len(pages) == len(set(pages)) <= 3  # each of the three pages is asked for at most once


async def test_fetch_pool_returns_empty_when_everything_was_seen(settings):
    cog, _ = make_cog(page_handler({1: [make_media(1)]}), settings)
    assert await cog.fetch_pool(Filters(), {1}) == []


async def test_another_one_shows_the_next_pick_without_calling_anilist(settings):
    cog, session = make_cog(page_handler({}), settings)
    view = RecommendView(cog, Filters(genre="Drama"), [make_media(5), make_media(6)], {4})
    interaction = make_interaction()

    await view.another.callback(interaction)

    assert session.calls == []
    kwargs = interaction.edit_original_response.call_args.kwargs
    assert kwargs["embed"].url == "https://anilist.co/anime/6"
    assert "Drama" in kwargs["embed"].footer.text
    assert view.seen == {4, 6}


async def test_another_one_refetches_when_the_pool_runs_dry(settings):
    cog, session = make_cog(page_handler({p: [make_media(7)] for p in (1, 2, 3)}), settings)
    view = RecommendView(cog, Filters(), [], {1})
    interaction = make_interaction()
    await view.another.callback(interaction)
    assert session.calls  # it had to ask AniList
    assert interaction.edit_original_response.call_args.kwargs["embed"].url.endswith("/7")


async def test_another_one_disables_itself_when_nothing_is_left(settings):
    cog, _ = make_cog(page_handler({1: [make_media(1)]}), settings)
    view = RecommendView(cog, Filters(), [], {1})
    interaction = make_interaction()
    await view.another.callback(interaction)
    assert view.another.disabled is True
    assert "everything I found" in interaction.edit_original_response.call_args.kwargs["content"]


async def test_another_one_reports_anilist_trouble_privately(settings):
    from kagari.anilist import AniListUnavailable

    cog, _ = make_cog(lambda q, v: AniListUnavailable("down"), settings)
    view = RecommendView(cog, Filters(), [], set())
    interaction = make_interaction()
    await view.another.callback(interaction)
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True
    interaction.edit_original_response.assert_not_awaited()


async def test_view_disables_its_button_on_timeout(settings):
    cog, _ = make_cog(page_handler({}), settings)
    view = RecommendView(cog, Filters(), [], set())
    view.message = make_interaction().followup.send.return_value
    await view.on_timeout()
    assert view.another.disabled is True
    view.message.edit.assert_awaited_once_with(view=view)


def test_genre_choices_fit_discord_limits():
    assert 1 <= len(GENRES) <= 25
    assert all(1 <= len(g) <= 100 for g in GENRES)


async def test_two_quick_presses_do_not_refill_the_pool_twice(settings):
    cog, session = make_cog(
        page_handler({p: [make_media(1), make_media(2)] for p in (1, 2, 3)}), settings
    )
    view = RecommendView(cog, Filters(), [], set())
    first, second = make_interaction(), make_interaction()

    await asyncio.gather(view.another.callback(first), view.another.callback(second))

    shown = {
        first.edit_original_response.call_args.kwargs["embed"].url,
        second.edit_original_response.call_args.kwargs["embed"].url,
    }
    assert shown == {"https://anilist.co/anime/1", "https://anilist.co/anime/2"}
    assert len(session.calls) == 1


# ---------------------------------------------------------------- picks from the title list


def ready_catalog(count=40, **entry_kw):
    """A finished catalog of `count` titles; ids 1..count, popularity order = id order."""
    catalog = Catalog(rng=random.Random(7))
    catalog._set_entries(
        [
            Entry.from_media(
                {"id": i, "title": {"romaji": f"Show {i}"}, "format": "TV", "genres": ["Drama"],
                 "averageScore": 75, "episodes": 12, **entry_kw}
            )
            for i in range(1, count + 1)
        ]
    )  # fmt: skip
    catalog.complete = True
    return catalog


def by_id(q, v):
    return {"Media": make_media(v["id"])}


def asked_for_ids(session):
    return [c["variables"]["id"] for c in session.calls]


async def test_with_a_catalog_the_pick_is_one_lookup_not_a_popularity_page(settings):
    cog, session = make_cog(by_id, settings, ready_catalog())
    interaction = make_interaction()

    await cog.recommend.callback(cog, interaction, None, None, None)

    assert len(session.calls) == 1 and set(session.calls[0]["variables"]) == {"id"}
    kwargs = interaction.followup.send.call_args.kwargs
    assert kwargs["embed"].footer.text == "Data from AniList · 40 possible picks"
    assert kwargs["view"].pool == []  # the old top-150 pool is not involved


async def test_every_title_in_the_list_can_be_picked_not_just_the_popular_ones(settings):
    cog, session = make_cog(by_id, settings, ready_catalog(40), budget=90)
    for _ in range(400):  # AniList answers are cached, so each title costs one request at most
        await cog.next_media(Filters(), set(), [])
    seen = set(asked_for_ids(session))
    assert min(seen) == 1 and max(seen) == 40 and len(seen) >= 38  # the whole range, no favourites


async def test_filters_are_applied_to_the_list_not_sent_to_anilist(settings):
    catalog = ready_catalog(10)
    catalog._set_entries(
        [
            e if e.id % 2 else Entry(**{**e.__dict__, "genres": ("Comedy",)})
            for e in catalog._entries
        ]
    )
    catalog.complete = True
    cog, session = make_cog(by_id, settings, catalog)
    for _ in range(20):
        await cog.next_media(Filters(genre="Comedy"), set(), [])
    assert all(i % 2 == 0 for i in asked_for_ids(session))  # only the Comedy ones (even ids)
    assert all("genre" not in c["variables"] for c in session.calls)


async def test_nothing_matching_gets_the_friendly_message_without_asking_anilist(settings):
    cog, session = make_cog(by_id, settings, ready_catalog(10))
    interaction = make_interaction()
    await cog.recommend.callback(cog, interaction, "Horror", None, None)
    assert "couldn't find anything" in interaction.followup.send.call_args.args[0]
    assert session.calls == []


async def test_another_one_never_repeats_and_finally_says_that_is_everything(settings):
    cog, session = make_cog(by_id, settings, ready_catalog(3))
    interaction = make_interaction()
    await cog.recommend.callback(cog, interaction, None, None, None)
    view = interaction.followup.send.call_args.kwargs["view"]

    for _ in range(2):
        await view.another.callback(make_interaction())
    assert sorted(asked_for_ids(session)) == [1, 2, 3]  # three different titles

    last = make_interaction()
    await view.another.callback(last)
    assert view.another.disabled is True
    assert "everything I found" in last.edit_original_response.call_args.kwargs["content"]


async def test_a_title_that_vanished_from_anilist_is_skipped_and_never_offered_again(settings):
    def handler(q, v):
        if v["id"] == 1:
            return FakeResponse(404, {"errors": [{"status": 404, "message": "Not Found"}]})
        return {"Media": make_media(v["id"])}

    cog, session = make_cog(handler, settings, ready_catalog(2))
    seen: set[int] = set()
    media, total = await cog.next_media(Filters(), seen, [])
    assert media["id"] == 2 and total == 2
    assert 1 in seen or asked_for_ids(session) == [2]


async def test_gives_up_after_a_few_vanished_titles(settings):
    gone = FakeResponse(404, {"errors": [{"status": 404, "message": "Not Found"}]})
    cog, session = make_cog(lambda q, v: gone, settings, ready_catalog(20))
    media, total = await cog.next_media(Filters(), set(), [])
    assert media is None and total == 20 and len(session.calls) == 3


async def test_a_small_unfinished_catalog_is_not_used_for_random_picks(settings):
    # While the list is still building (first run), the old top-150 behaviour covers for it.
    catalog = ready_catalog(40)
    catalog.complete = False
    cog, session = make_cog(
        page_handler({p: [make_media(p * 10 + i) for i in range(5)] for p in (1, 2, 3)}),
        settings,
        catalog,
    )
    interaction = make_interaction()
    await cog.recommend.callback(cog, interaction, None, None, None)
    assert "id" not in session.calls[0]["variables"] and "page" in session.calls[0]["variables"]
    assert "possible" not in interaction.followup.send.call_args.kwargs["embed"].footer.text


async def test_an_unfinished_but_large_catalog_is_already_random_enough(settings):
    catalog = ready_catalog(1000)
    catalog.complete = False
    cog, session = make_cog(by_id, settings, catalog)
    await cog.next_media(Filters(), set(), [])
    assert "id" in session.calls[0]["variables"]

import logging
from types import SimpleNamespace

import discord
import pytest

from kagari import db as db_module
from kagari.anilist import AniListUnavailable
from kagari.cogs.lookup import LookupCog, resolve_media
from kagari.cogs.watchlist import (
    CARDS_PER_PAGE,
    STATUS_NAMES,
    WatchlistCog,
    WatchlistView,
    build_card,
    choice_label,
    list_choices,
    match_item,
    named,
    page_count,
    safe,
)
from kagari.db import COMPLETED, PLANNING, WATCHING, WatchItem, WatchlistDB, WatchlistUnavailable
from tests.conftest import FakeResponse, make_bot, make_client, make_interaction, make_media

FRIEREN = make_media(154587, title={"english": "Frieren", "romaji": "Sousou no Frieren"})


def media_handler(*medias):
    """Answers /anime lookups: by id or search from the given media."""
    by_id = {m["id"]: m for m in medias}

    def handler(query, variables):
        if "ids" in variables:  # several shows at once, as /watchlist list asks
            return {"Page": {"media": [by_id[i] for i in variables["ids"] if i in by_id]}}
        if "id" in variables:
            return {"Media": by_id.get(variables["id"])}
        return {"Media": medias[0]} if medias else {"Media": None}

    return handler


def make_cog(settings, *medias):
    client, session, _ = make_client(media_handler(*medias))
    bot = make_bot(client, settings)
    return WatchlistCog(bot), session, bot


async def call(command, cog, interaction=None, *args, **kwargs):
    interaction = interaction or make_interaction()
    await command.callback(cog, interaction, *args, **kwargs)
    return interaction


def said(interaction):
    """The text of the one message a command sent with followup.send."""
    return interaction.followup.send.call_args.args[0]


async def put(cog, user=42, *rows):
    for anime_id, title, status, year, *rating in rows:
        await cog.db.add(user, anime_id, title, year, status)
        if rating:
            await cog.db.rate(user, anime_id, rating[0])


# ---------------------------------------------------------------- helpers


def item(id=1, title="Frieren", status=WATCHING, year=2023, rating=None):
    return WatchItem(id, title, year, status, rating)


def test_safe_strips_markdown_and_pings():
    text = safe("**bold** @everyone <@123456789012345678> `code`")
    assert text.startswith("\\*\\*bold\\*\\*") and "\\`code\\`" in text
    assert "@everyone" not in text and "@\u200beveryone" in text  # a zero-width space breaks it
    assert "<@123456789012345678>" not in text
    assert len(safe("x" * 500)) <= 80


def test_named():
    assert named(item()) == "**Frieren** (2023)"
    assert named(item(year=None)) == "**Frieren**"


def test_choice_labels_fit_discords_limit_and_keep_the_status():
    label = choice_label(item(title="T" * 300, status=COMPLETED, rating=7))
    assert len(label) <= 100
    assert label.endswith("(2023) · Completed · ⭐ 7/10")
    assert choice_label(item(year=None, status=PLANNING)) == "Frieren · Plan to watch"


# ---------------------------------------------------------------- finding a show on your list

LIST = [
    item(1, "Fate/stay night", WATCHING, 2006),
    item(2, "Fate/Zero", COMPLETED, 2011),
    item(3, "Frieren: Beyond Journey's End", PLANNING, 2023),
    item(4, "86 EIGHTY-SIX", PLANNING, 2021),
    item(5, "One Piece", WATCHING, 1999),
    item(6, "One Punch Man", COMPLETED, 2015),
]


def test_an_autocomplete_value_picks_exactly_that_show():
    assert match_item(LIST, "id:3")[0].anime_id == 3
    assert match_item(LIST, "id:999") == (None, "none")
    assert match_item(LIST, "id:abc") == (None, "none")
    assert match_item(LIST, "id:") == (None, "none")


def test_a_numeric_title_is_not_mistaken_for_an_id():
    assert match_item(LIST, "86")[0].anime_id == 4  # the show named 86, not anime id 86


def test_typed_text_matches_exactly_then_by_start_then_by_words():
    assert match_item(LIST, "fate zero")[0].anime_id == 2  # words, punctuation ignored
    assert match_item(LIST, "FRIEREN")[0].anime_id == 3
    assert match_item(LIST, "journey end")[0].anime_id == 3
    assert match_item(LIST, "eighty")[0].anime_id == 4


def test_typed_text_that_fits_several_shows_is_ambiguous():
    assert match_item(LIST, "fate") == (None, "ambiguous")
    assert match_item(LIST, "one p") == (None, "ambiguous")


def test_an_exact_title_wins_over_longer_titles_that_contain_it():
    shows = [item(1, "Naruto", WATCHING), item(2, "Naruto Shippuden", WATCHING)]
    assert match_item(shows, "naruto")[0].anime_id == 1


def test_unknown_or_empty_text_matches_nothing():
    assert match_item(LIST, "zzzz") == (None, "none")
    assert match_item(LIST, "🔥") == (None, "none")
    assert match_item(LIST, "   ") == (None, "none")
    assert match_item([], "fate") == (None, "none")


def test_suggestions_are_filtered_by_what_is_typed():
    assert [c.value for c in list_choices(LIST, "one")] == ["id:5", "id:6"]
    assert [c.value for c in list_choices(LIST, "stay")] == ["id:1"]
    assert list_choices(LIST, "zzzz") == []


def test_suggestions_put_titles_that_start_with_the_text_first():
    shows = [
        item(1, "The Fate", WATCHING),
        item(2, "Fate", WATCHING),
        item(3, "Fate Two", WATCHING),
    ]
    assert [c.value for c in list_choices(shows, "fate")] == ["id:2", "id:3", "id:1"]


def test_with_nothing_typed_the_first_25_shows_are_suggested():
    many = [item(i, f"Show {i:03}", PLANNING) for i in range(60)]
    choices = list_choices(many, "")
    assert len(choices) == 25 and choices[0].value == "id:0"
    assert all(len(c.name) <= 100 and len(c.value) <= 100 for c in choices)
    assert len(list_choices(many, "show")) == 25


# ---------------------------------------------------------------- the list cards


def test_pages():
    assert CARDS_PER_PAGE == 5
    assert [page_count(n) for n in (0, 1, 5, 6, 11)] == [1, 1, 1, 2, 3]


def test_a_card_shows_your_status_and_rating_then_the_details_from_anilist():
    media = make_media(1)
    card = build_card(item(1, "My Frieren", COMPLETED, rating=9), media)
    assert card.title == "My Frieren"  # the title as saved on your list
    assert card.url == "https://anilist.co/anime/1"
    assert card.thumbnail.url == "https://img.example/cover.jpg"
    assert card.color.value == 0xE4A15D  # the cover art's main colour
    assert card.description.split("\n") == [
        "✅ **Completed** · ⭐ Your rating: 9/10",
        "📺 TV · 28 eps",
        "🗓️ Finished · started Sep 29, 2023",
        "⭐ 9.1/10 on AniList · Adventure, Drama, Fantasy",
    ]


def test_each_status_has_its_own_first_line():
    media = make_media(1)
    first_lines = {
        status: build_card(item(1, status=status), media).description.split("\n")[0]
        for status in (WATCHING, PLANNING, COMPLETED)
    }
    assert first_lines == {
        WATCHING: "▶️ **Watching**",
        PLANNING: "🕒 **Plan to watch**",
        COMPLETED: "✅ **Completed** · not rated yet",
    }


def test_a_card_without_anilist_details_uses_what_was_saved():
    card = build_card(item(1, "Frieren", WATCHING, year=2023), None)
    assert card.title == "Frieren" and card.url is None and card.thumbnail.url is None
    assert card.description.split("\n") == ["▶️ **Watching**", "🗓️ 2023"]
    assert build_card(item(1, "Frieren", PLANNING, year=None), {}).description == (
        "🕒 **Plan to watch**"
    )


def test_a_card_with_a_sparse_anilist_entry_just_has_fewer_lines():
    sparse = {"id": 1, "title": {"romaji": "X"}, "coverImage": {"color": "not a colour"}}
    card = build_card(item(1, "X", WATCHING, year=2020), sparse)
    assert card.description == "▶️ **Watching**"  # AniList gave nothing more; no year line either
    assert card.thumbnail.url is None


def test_a_page_of_huge_titles_stays_inside_discords_limits():
    media = make_media(1, genres=["G" * 200] * 3)
    cards = [
        build_card(item(i, "Very Long Title " * 50, COMPLETED, rating=10), media)
        for i in range(CARDS_PER_PAGE)
    ]
    assert all(len(card.title) <= 256 and len(card.description) <= 4096 for card in cards)
    assert sum(len(card) for card in cards) <= 6000


def fake_anilist(*medias, fail=False):
    by_id = {m["id"]: m for m in medias}

    def handler(query, variables):
        if fail:
            return AniListUnavailable("down")
        return {"Page": {"media": [by_id[i] for i in variables["ids"] if i in by_id]}}

    client, session, _ = make_client(handler)
    return client, session


def many(count, status=PLANNING, first=1):
    return [item(first + i, f"Show {first + i:02}", status) for i in range(count)]


def medias_for(shows):
    return [make_media(s.anime_id) for s in shows]


async def test_view_pages_and_only_its_owner_can_use_it():
    shows = many(12)
    client, session = fake_anilist(*medias_for(shows))
    view = WatchlistView(42, client, shows)
    assert view.pages == 3 and [type(c) for c in view.children] == [discord.ui.Button] * 3
    assert view.previous_page.disabled and not view.next_page.disabled

    first = await view.payload()
    assert [e.title for e in first["embeds"]] == [f"Show {n:02}" for n in range(1, 6)]
    assert "page 1/3" in first["content"] and first["view"] is view
    assert session.calls[-1]["variables"] == {"ids": [1, 2, 3, 4, 5]}  # one request per page

    interaction = make_interaction()
    await view.next_page.callback(interaction)
    interaction.response.defer.assert_awaited_once()
    await view.next_page.callback(interaction)
    assert view.page == 2 and view.next_page.disabled and view.indicator.label == "3 / 3"
    edited = interaction.edit_original_response.call_args.kwargs
    assert [e.title for e in edited["embeds"]] == ["Show 11", "Show 12"]  # the short last page
    assert "page 3/3" in edited["content"] and edited["view"] is view
    assert session.calls[-1]["variables"] == {"ids": [11, 12]}

    await view.next_page.callback(interaction)  # already on the last page
    assert view.page == 2
    await view.previous_page.callback(interaction)
    assert (
        view.page == 1
        and "page 2/3" in interaction.edit_original_response.call_args.kwargs["content"]
    )

    stranger = make_interaction(user_id=7)
    assert await view.interaction_check(stranger) is False
    assert stranger.response.send_message.call_args.kwargs["ephemeral"] is True
    assert await view.interaction_check(make_interaction(user_id=42)) is True


async def test_the_status_button_goes_through_the_statuses_you_have_and_back_to_all():
    shows = many(7, WATCHING) + many(2, COMPLETED, first=20)  # nothing is planned
    client, _ = fake_anilist(*medias_for(shows))
    view = WatchlistView(42, client, shows)
    assert view.status_button.label == "Status: All" and view.pages == 2

    interaction = make_interaction()
    seen = []
    for _ in range(3):
        await view.status_button.callback(interaction)
        seen.append((view.status, view.status_button.label))
    assert seen == [
        (WATCHING, "Status: Watching"),
        (COMPLETED, "Status: Completed"),  # Plan to watch is skipped: there is nothing in it
        (None, "Status: All"),
    ]


async def test_changing_status_starts_again_on_page_one_and_redraws_the_buttons():
    shows = many(7, WATCHING) + many(2, COMPLETED, first=20)
    client, _ = fake_anilist(*medias_for(shows))
    view = WatchlistView(42, client, shows)
    await view.next_page.callback(make_interaction())
    assert view.page == 1

    interaction = make_interaction()
    await view.status_button.callback(interaction)  # Watching: 7 shows, 2 pages
    assert view.page == 0 and view.pages == 2
    edited = interaction.edit_original_response.call_args.kwargs
    assert "Watching · 7 shows · page 1/2" in edited["content"]
    assert len(edited["embeds"]) == 5 and all("Watching" in e.description for e in edited["embeds"])

    await view.status_button.callback(interaction)  # Completed: 2 shows, one page
    assert view.pages == 1
    assert view.children == [view.status_button]  # no paging buttons for a single page
    edited = interaction.edit_original_response.call_args.kwargs
    assert [e.title for e in edited["embeds"]] == ["Show 20", "Show 21"]

    await view.status_button.callback(interaction)  # back to All: paging buttons return
    assert view.pages == 2 and view.next_page in view.children and view.previous_page.disabled


async def test_with_a_single_status_there_is_no_status_button():
    shows = many(7)
    client, _ = fake_anilist()
    view = WatchlistView(42, client, shows)
    assert view.status_button not in view.children and view.next_page in view.children


async def test_the_list_can_start_on_one_status_and_ignores_an_unknown_one():
    shows = many(2, WATCHING) + many(2, COMPLETED, first=20)
    client, _ = fake_anilist()
    assert WatchlistView(42, client, shows, COMPLETED).status == COMPLETED
    assert WatchlistView(42, client, shows, PLANNING).status is None  # nothing planned
    assert WatchlistView(42, client, shows, "DROPPED").status is None


async def test_the_message_names_the_scope_and_counts_everything_you_have():
    shows = many(2, WATCHING) + many(1, PLANNING, first=10) + many(3, COMPLETED, first=20)
    client, _ = fake_anilist()
    view = WatchlistView(42, client, shows, COMPLETED)
    text = view.content()
    assert "**Your watchlist** · Completed · 3 shows · page 1/1" in text
    assert "Watching 2 · Plan to watch 1 · Completed 3" in text  # the counts ignore the filter
    assert "1 show ·" in WatchlistView(42, client, shows[:1]).content()


async def test_when_anilist_does_not_answer_the_cards_still_appear_from_saved_data():
    shows = many(7)
    client, _ = fake_anilist(fail=True)
    view = WatchlistView(42, client, shows)
    payload = await view.payload()
    assert [e.title for e in payload["embeds"]] == [f"Show {n:02}" for n in range(1, 6)]
    assert all(e.thumbnail.url is None for e in payload["embeds"])
    assert "covers and scores are missing" in payload["content"]

    view.anilist = fake_anilist(*medias_for(shows))[0]  # AniList is back: the note goes away
    payload = await view.payload()
    assert "missing" not in payload["content"]
    assert all(e.thumbnail.url for e in payload["embeds"])


async def test_a_show_anilist_no_longer_lists_gets_a_saved_data_card():
    shows = [item(1, "Known"), item(2, "Gone")]
    client, _ = fake_anilist(make_media(1))
    payload = await WatchlistView(42, client, shows).payload()
    known, gone = payload["embeds"]
    assert known.thumbnail.url and not gone.thumbnail.url and gone.title == "Gone"
    assert "missing" not in payload["content"]  # AniList answered; it just does not know that one


async def test_a_second_press_while_a_page_is_loading_is_ignored():
    shows = many(12)
    client, session = fake_anilist(*medias_for(shows))
    view = WatchlistView(42, client, shows)
    view.busy = True
    interaction = make_interaction()
    await view.next_page.callback(interaction)
    interaction.response.defer.assert_awaited_once()
    interaction.edit_original_response.assert_not_awaited()
    assert view.page == 0 and session.calls == []


async def test_a_failed_redraw_does_not_leave_the_view_stuck():
    shows = many(12)
    client, _ = fake_anilist(*medias_for(shows))
    view = WatchlistView(42, client, shows)
    interaction = make_interaction()
    interaction.edit_original_response.side_effect = discord.HTTPException(
        SimpleNamespace(status=500, reason="x"), "boom"
    )
    with pytest.raises(discord.HTTPException):
        await view.next_page.callback(interaction)
    assert view.busy is False


async def test_view_timeout_disables_the_buttons():
    client, _ = fake_anilist()
    view = WatchlistView(42, client, many(25))
    view.message = make_interaction().followup.send.return_value
    await view.on_timeout()
    assert all(child.disabled for child in view.children)
    view.message.edit.assert_awaited_once()
    await WatchlistView(42, client, [item()]).on_timeout()  # never sent: nothing to edit


# ---------------------------------------------------------------- /watchlist add


async def test_add_by_autocomplete_value_adds_to_plan_to_watch(settings):
    cog, session, _ = make_cog(settings, FRIEREN)
    interaction = await call(cog.add, cog, None, "id:154587")
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    assert session.calls[0]["variables"] == {"id": 154587}
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True
    assert "✅ Added **Frieren** (2023) to your watchlist as **Plan to watch**." == said(
        interaction
    )
    assert await cog.db.get(42, 154587) == WatchItem(154587, "Frieren", 2023, PLANNING, None)


async def test_add_with_a_status(settings):
    cog, _, _ = make_cog(settings, FRIEREN)
    interaction = await call(cog.add, cog, None, "id:154587", WATCHING)
    assert "as **Watching**" in said(interaction)
    assert (await cog.db.get(42, 154587)).status == WATCHING


async def test_adding_as_completed_points_to_rating(settings):
    cog, _, _ = make_cog(settings, FRIEREN)
    interaction = await call(cog.add, cog, None, "id:154587", COMPLETED)
    assert "as **Completed**" in said(interaction) and "/watchlist rate" in said(interaction)


async def test_an_unknown_status_value_becomes_plan_to_watch(settings):
    cog, _, _ = make_cog(settings, FRIEREN)
    await call(cog.add, cog, None, "id:154587", "DROPPED")
    assert (await cog.db.get(42, 154587)).status == PLANNING


async def test_add_by_typed_text_searches_like_anime_does(settings):
    cog, session, _ = make_cog(settings, FRIEREN)
    await call(cog.add, cog, None, "  Frieren ")
    assert session.calls[0]["variables"] == {"search": "Frieren"}
    assert (await cog.db.get(42, 154587)).title == "Frieren"


async def test_a_numeric_title_is_searched_not_taken_as_an_id(settings):
    cog, session, _ = make_cog(settings, make_media(19, title={"english": "86 EIGHTY-SIX"}))
    await call(cog.add, cog, None, "86")
    assert session.calls[0]["variables"] == {"search": "86"}


async def test_the_year_falls_back_to_the_start_date(settings):
    media = make_media(7, seasonYear=None, startDate={"year": 1999, "month": 1, "day": 1})
    cog, _, _ = make_cog(settings, media)
    await call(cog.add, cog, None, "id:7")
    assert (await cog.db.get(42, 7)).year == 1999
    media = make_media(8, seasonYear=None, startDate=None)
    cog, _, _ = make_cog(settings, media)
    await call(cog.add, cog, None, "id:8")
    assert (await cog.db.get(42, 8)).year is None


async def test_adding_a_show_already_on_the_list_changes_nothing(settings):
    cog, _, _ = make_cog(settings, FRIEREN)
    await call(cog.add, cog, None, "id:154587", WATCHING)
    interaction = await call(cog.add, cog, None, "id:154587", COMPLETED)
    assert "already on your watchlist as **Watching**" in said(interaction)
    assert "/watchlist set" in said(interaction)
    assert (await cog.db.get(42, 154587)).status == WATCHING


async def test_add_not_found_says_so_without_pinging_anyone(settings):
    body = {"data": {"Media": None}, "errors": [{"message": "Not Found.", "status": 404}]}
    client, _, _ = make_client(lambda q, v: FakeResponse(404, body))
    cog = WatchlistCog(make_bot(client, settings))
    interaction = await call(cog.add, cog, None, "@everyone **zzzz**")
    assert "couldn't find an anime matching" in said(interaction)
    assert interaction.followup.send.call_args.kwargs["allowed_mentions"].everyone is False
    assert await cog.db.items(42) == []


async def test_adult_shows_cannot_be_added(settings):
    cog, _, _ = make_cog(settings, make_media(9, isAdult=True))
    interaction = await call(cog.add, cog, None, "id:9")
    assert "couldn't find" in said(interaction)
    assert await cog.db.items(42) == []


async def test_blank_title_is_refused_before_anything_happens(settings):
    cog, session, _ = make_cog(settings, FRIEREN)
    interaction = await call(cog.add, cog, None, "   ")
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
    interaction.response.defer.assert_not_awaited()
    assert session.calls == []


async def test_a_full_watchlist_says_so(settings, monkeypatch):
    monkeypatch.setattr(db_module, "MAX_ITEMS", 1)
    cog, _, _ = make_cog(settings, FRIEREN)
    await put(cog, 42, (1, "Other", PLANNING, 2000))
    interaction = await call(cog.add, cog, None, "id:154587")
    assert "is full" in said(interaction) and "/watchlist remove" in said(interaction)


async def test_a_title_with_markdown_and_mentions_is_shown_safely(settings):
    media = make_media(5, title={"english": "**Bold** @everyone"})
    cog, _, _ = make_cog(settings, media)
    interaction = await call(cog.add, cog, None, "id:5")
    assert "\\*\\*Bold\\*\\*" in said(interaction)
    assert interaction.followup.send.call_args.kwargs["allowed_mentions"].everyone is False


# ---------------------------------------------------------------- /watchlist list


async def test_an_empty_list_says_how_to_start(settings):
    cog, _, _ = make_cog(settings)
    interaction = await call(cog.show_list, cog)
    assert "empty" in said(interaction) and "/watchlist add" in said(interaction)
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True


async def test_listing_one_status_that_has_no_shows(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "A", PLANNING, 2020))
    interaction = await call(cog.show_list, cog, None, COMPLETED)
    assert "nothing marked **Completed**" in said(interaction)


async def test_a_short_list_is_private_cards_without_buttons(settings):
    cog, session, _ = make_cog(settings, make_media(1), make_media(2))
    await put(cog, 42, (1, "Beta", WATCHING, 2020), (2, "Alpha", WATCHING, 2019))
    interaction = await call(cog.show_list, cog)
    sent = interaction.followup.send.call_args.kwargs
    assert sent["ephemeral"] is True and "view" not in sent
    assert sent["allowed_mentions"].everyone is False and sent["wait"] is True
    assert [e.title for e in sent["embeds"]] == ["Alpha", "Beta"]  # A to Z within a status
    assert all(e.thumbnail.url == "https://img.example/cover.jpg" for e in sent["embeds"])
    assert "Your watchlist" in sent["content"]
    assert [c["variables"] for c in session.calls] == [{"ids": [1, 2]}]  # one request


async def test_cards_come_watching_first_then_plan_to_watch_then_completed(settings):
    cog, _, _ = make_cog(settings)
    await put(
        cog,
        42,
        (1, "C done", COMPLETED, 2020, 8),
        (2, "B plan", PLANNING, 2020),
        (3, "A watch", WATCHING, 2020),
    )
    sent = (await call(cog.show_list, cog)).followup.send.call_args.kwargs
    assert [e.title for e in sent["embeds"]] == ["A watch", "B plan", "C done"]
    assert "⭐ Your rating: 8/10" in sent["embeds"][2].description


async def test_a_list_with_several_statuses_has_a_status_button_even_when_short(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "A", PLANNING, 2020), (2, "B", WATCHING, 2020))
    interaction = await call(cog.show_list, cog)
    view = interaction.followup.send.call_args.kwargs["view"]
    assert view.children == [view.status_button]
    assert view.message is interaction.followup.send.return_value


async def test_a_long_list_comes_with_paging_buttons(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, *[(i, f"Show {i:02}", PLANNING, 2020) for i in range(1, 14)])
    interaction = await call(cog.show_list, cog)
    sent = interaction.followup.send.call_args.kwargs
    view = sent["view"]
    assert isinstance(view, WatchlistView) and view.pages == 3
    assert len(sent["embeds"]) == CARDS_PER_PAGE and "page 1/3" in sent["content"]
    assert view.message is interaction.followup.send.return_value


async def test_the_status_filter_is_where_the_list_starts(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "A", PLANNING, 2020), (2, "B", WATCHING, 2020))
    sent = (await call(cog.show_list, cog, None, WATCHING)).followup.send.call_args.kwargs
    assert "Watching · 1 show" in sent["content"]
    assert [e.title for e in sent["embeds"]] == ["B"]
    assert sent["view"].status_button.label == "Status: Watching"  # and you can still widen it


async def test_an_unknown_status_filter_lists_everything(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "A", PLANNING, 2020), (2, "B", WATCHING, 2020))
    sent = (await call(cog.show_list, cog, None, "DROPPED")).followup.send.call_args.kwargs
    assert [e.title for e in sent["embeds"]] == ["B", "A"] and "all" in sent["content"]


async def test_you_only_ever_see_your_own_list(settings):
    cog, session, _ = make_cog(settings)
    await put(cog, 42, (1, "Mine", PLANNING, 2020))
    await put(cog, 7, (2, "Theirs", PLANNING, 2020))
    sent = (await call(cog.show_list, cog)).followup.send.call_args.kwargs
    assert [e.title for e in sent["embeds"]] == ["Mine"]
    assert session.calls[0]["variables"] == {"ids": [1]}  # AniList is not even asked about theirs


async def test_listing_still_works_when_anilist_is_down(settings):
    client, _, _ = make_client(lambda q, v: AniListUnavailable("down"))
    cog = WatchlistCog(make_bot(client, settings))
    await put(cog, 42, (1, "Offline Show", WATCHING, 2020))
    sent = (await call(cog.show_list, cog)).followup.send.call_args.kwargs
    assert [e.title for e in sent["embeds"]] == ["Offline Show"]
    assert "covers and scores are missing" in sent["content"]


# ---------------------------------------------------------------- /watchlist set


async def test_set_moves_a_show_and_says_where_from_and_to(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", PLANNING, 2023))
    interaction = await call(cog.set_status, cog, None, "id:1", WATCHING)
    assert said(interaction) == "▶️ Moved **Frieren** (2023) from **Plan to watch** to **Watching**."
    assert (await cog.db.get(42, 1)).status == WATCHING


async def test_set_by_typed_title(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", PLANNING, 2023))
    await call(cog.set_status, cog, None, "frieren", COMPLETED)
    assert (await cog.db.get(42, 1)).status == COMPLETED


async def test_completing_a_show_points_to_rating(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", WATCHING, 2023))
    interaction = await call(cog.set_status, cog, None, "id:1", COMPLETED)
    assert "to **Completed**" in said(interaction) and "/watchlist rate" in said(interaction)


async def test_moving_a_rated_show_back_says_the_rating_was_cleared(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", COMPLETED, 2023, 9))
    interaction = await call(cog.set_status, cog, None, "id:1", WATCHING)
    assert "Its rating of 9/10 was cleared." in said(interaction)
    assert (await cog.db.get(42, 1)).rating is None


async def test_moving_an_unrated_show_back_does_not_mention_ratings(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", COMPLETED, 2023))
    interaction = await call(cog.set_status, cog, None, "id:1", PLANNING)
    assert "rating" not in said(interaction)


async def test_set_to_the_same_status_changes_nothing(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", COMPLETED, 2023, 9))
    interaction = await call(cog.set_status, cog, None, "id:1", COMPLETED)
    assert "already **Completed**" in said(interaction)
    assert (await cog.db.get(42, 1)).rating == 9


async def test_set_with_an_unknown_status_is_refused(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", PLANNING, 2023))
    interaction = await call(cog.set_status, cog, None, "id:1", "DROPPED")
    assert "pick a status" in said(interaction)
    assert (await cog.db.get(42, 1)).status == PLANNING


async def test_set_for_a_show_that_is_not_on_the_list(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", PLANNING, 2023))
    interaction = await call(cog.set_status, cog, None, "Naruto @everyone", WATCHING)
    assert "couldn't find **Naruto" in said(interaction) and "/watchlist list" in said(interaction)
    assert interaction.followup.send.call_args.kwargs["allowed_mentions"].everyone is False
    interaction = await call(cog.set_status, cog, None, "id:99", WATCHING)
    assert "couldn't find **that show**" in said(interaction)


async def test_set_with_ambiguous_text_asks_for_a_pick(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Fate/Zero", PLANNING, 2011), (2, "Fate/stay night", PLANNING, 2006))
    interaction = await call(cog.set_status, cog, None, "fate", WATCHING)
    assert "More than one show" in said(interaction)
    assert [i.status for i in await cog.db.items(42)] == [PLANNING, PLANNING]


async def test_you_cannot_change_someone_elses_list(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 7, (1, "Theirs", PLANNING, 2020))
    interaction = await call(cog.set_status, cog, make_interaction(user_id=42), "id:1", WATCHING)
    assert "couldn't find" in said(interaction)
    assert (await cog.db.get(7, 1)).status == PLANNING


# ---------------------------------------------------------------- /watchlist rate


async def test_rating_a_completed_show(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", COMPLETED, 2023))
    interaction = await call(cog.rate, cog, None, "id:1", 9)
    assert said(interaction) == "⭐ Rated **Frieren** (2023) 9/10."
    assert (await cog.db.get(42, 1)).rating == 9


async def test_rating_again_mentions_the_old_rating_only_when_it_changed(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", COMPLETED, 2023, 7))
    assert "(It was 7/10.)" in said(await call(cog.rate, cog, None, "id:1", 9))
    assert "It was" not in said(await call(cog.rate, cog, None, "id:1", 9))
    assert (await cog.db.get(42, 1)).rating == 9


@pytest.mark.parametrize("status", [PLANNING, WATCHING])
async def test_a_show_that_is_not_completed_cannot_be_rated(settings, status):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", status, 2023))
    interaction = await call(cog.rate, cog, None, "id:1", 9)
    assert STATUS_NAMES[status] in said(interaction)
    assert "once it is **Completed**" in said(interaction) and "/watchlist set" in said(interaction)
    assert (await cog.db.get(42, 1)).rating is None


async def test_rating_a_show_that_is_not_on_the_list(settings):
    cog, _, _ = make_cog(settings)
    interaction = await call(cog.rate, cog, None, "Frieren", 9)
    assert "couldn't find **Frieren**" in said(interaction)


# ---------------------------------------------------------------- /watchlist remove


async def test_remove_deletes_the_show(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", PLANNING, 2023), (2, "Other", PLANNING, 2020))
    interaction = await call(cog.remove, cog, None, "id:1")
    assert said(interaction) == "🗑️ Removed **Frieren** (2023) from your watchlist."
    assert [i.anime_id for i in await cog.db.items(42)] == [2]


async def test_remove_a_show_that_is_not_on_the_list(settings):
    cog, _, _ = make_cog(settings)
    interaction = await call(cog.remove, cog, None, "zzzz")
    assert "couldn't find" in said(interaction)


async def test_a_removed_show_can_be_added_again_without_its_old_rating(settings):
    cog, _, _ = make_cog(settings, FRIEREN)
    await put(cog, 42, (154587, "Frieren", COMPLETED, 2023, 9))
    await call(cog.remove, cog, None, "id:154587")
    await call(cog.add, cog, None, "id:154587", COMPLETED)
    assert (await cog.db.get(42, 154587)).rating is None


# ---------------------------------------------------------------- suggestions and failures


async def test_the_list_suggestions_come_from_your_own_list(settings):
    cog, _, _ = make_cog(settings)
    await put(cog, 42, (1, "Frieren", COMPLETED, 2023, 9), (2, "Naruto", PLANNING, 2002))
    await put(cog, 7, (3, "Frieren Two", PLANNING, 2030))
    interaction = make_interaction()
    for method in (cog.set_autocomplete, cog.rate_autocomplete, cog.remove_autocomplete):
        choices = await method(interaction, "frie")
        assert [(c.name, c.value) for c in choices] == [
            ("Frieren (2023) · Completed · ⭐ 9/10", "id:1")
        ]
    assert len(await cog.set_autocomplete(interaction, "")) == 2


async def test_a_broken_database_never_breaks_the_suggestions(settings, caplog):
    cog, _, bot = make_cog(settings)

    async def broken(*args, **kwargs):
        raise WatchlistUnavailable()

    bot.watchlist.items = broken
    with caplog.at_level(logging.WARNING, logger="kagari.cogs.watchlist"):
        assert await cog.set_autocomplete(make_interaction(), "x") == []
    assert "Could not load watchlist suggestions" in caplog.text


async def test_a_broken_database_reaches_the_global_error_handler(settings, tmp_path):
    client, _, _ = make_client(media_handler(FRIEREN))
    bot = make_bot(client, settings, watchlist=WatchlistDB(tmp_path))  # a folder, not a file
    cog = WatchlistCog(bot)
    with pytest.raises(WatchlistUnavailable):
        await call(cog.show_list, cog)
    with pytest.raises(WatchlistUnavailable):
        await call(cog.add, cog, None, "id:154587")


async def test_add_suggestions_come_from_the_anime_cog(settings):
    cog, _, bot = make_cog(settings)
    seen = []

    async def suggest(text):
        seen.append(text)
        return ["choices"]

    bot.get_cog = lambda name: SimpleNamespace(suggest=suggest) if name == "LookupCog" else None
    assert await cog.add_autocomplete(make_interaction(), "fri") == ["choices"]
    assert seen == ["fri"]


async def test_add_suggestions_fall_back_to_a_plain_search_choice(settings):
    cog, _, _ = make_cog(settings)  # no /anime cog loaded
    choices = await cog.add_autocomplete(make_interaction(), " frieren ")
    assert [c.value for c in choices] == ["frieren"] and "frieren" in choices[0].name
    assert await cog.add_autocomplete(make_interaction(), "  ") == []


async def test_add_suggestions_use_the_real_anime_suggester(settings):
    results = [{"id": 5, "title": {"english": "Frieren"}, "seasonYear": 2023}]
    client, _, _ = make_client(lambda q, v: {"Page": {"media": results}})
    bot = make_bot(client, settings)
    bot.get_cog = lambda name: LookupCog(bot) if name == "LookupCog" else None
    cog = WatchlistCog(bot)
    choices = await cog.add_autocomplete(make_interaction(), "frieren")
    assert [(c.name, c.value) for c in choices] == [("Frieren (2023)", "id:5")]


async def test_resolve_media_uses_ids_and_searches(settings):
    client, session, _ = make_client(media_handler(FRIEREN))
    assert (await resolve_media(client, "id:154587"))["id"] == 154587
    assert session.calls[-1]["variables"] == {"id": 154587}
    await resolve_media(client, "Frieren")
    assert session.calls[-1]["variables"] == {"search": "Frieren"}


async def test_discord_sees_a_group_with_five_sub_commands(settings):
    cog, _, _ = make_cog(settings)
    assert cog.app_command.name == "watchlist"
    assert {c.name for c in cog.app_command.commands} == {"add", "list", "set", "rate", "remove"}
    assert isinstance(cog.app_command, discord.app_commands.Group)

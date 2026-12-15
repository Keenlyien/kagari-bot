import asyncio
import logging

import discord

from kagari.anilist import AniListRateLimited, AniListUnavailable
from kagari.catalog import Catalog, Entry
from kagari.cogs.lookup import LookupCog, RelatedView
from tests.conftest import FakeResponse, make_bot, make_client, make_interaction, make_media
from tests.test_franchise import edge
from tests.test_franchise import media as media_with_relations


def make_cog(handler, settings, catalog=None):
    client, session, _ = make_client(handler)
    return LookupCog(make_bot(client, settings, catalog)), session


async def test_search_by_title_sends_an_embed(settings):
    cog, session = make_cog(lambda q, v: {"Media": make_media()}, settings)
    interaction = make_interaction()

    await cog.anime.callback(cog, interaction, "  frieren ")

    assert session.calls[0]["variables"] == {"search": "frieren"}
    interaction.response.defer.assert_awaited_once()
    embed = interaction.followup.send.call_args.kwargs["embed"]
    assert embed.title == "Frieren: Beyond Journey's End"


async def test_id_from_autocomplete_looks_up_by_id(settings):
    cog, session = make_cog(lambda q, v: {"Media": make_media(154587)}, settings)
    await cog.anime.callback(cog, make_interaction(), "id:154587")
    assert session.calls[0]["variables"] == {"id": 154587}


async def test_a_numeric_title_is_still_a_title_search(settings):
    cog, session = make_cog(lambda q, v: {"Media": make_media(19)}, settings)
    await cog.anime.callback(cog, make_interaction(), "86")  # the show "86 Eighty-Six"
    assert session.calls[0]["variables"] == {"search": "86"}


async def test_not_found_message_cannot_ping_anyone(settings):
    body = {"data": {"Media": None}, "errors": [{"message": "Not Found.", "status": 404}]}
    cog, _ = make_cog(lambda q, v: FakeResponse(404, body), settings)
    interaction = make_interaction()

    await cog.anime.callback(cog, interaction, "@everyone <@123> **bold**")

    kwargs = interaction.followup.send.call_args.kwargs
    assert "couldn't find" in interaction.followup.send.call_args.args[0]
    assert kwargs["allowed_mentions"].everyone is False
    assert kwargs["allowed_mentions"].users is False
    assert "embed" not in kwargs


async def test_autocomplete_builds_valid_choices(settings):
    results = [
        {"id": i, "title": {"english": "T" * 150, "romaji": "R"}, "seasonYear": 2020 + i % 5}
        for i in range(10)
    ]
    cog, _ = make_cog(lambda q, v: {"Page": {"media": results}}, settings)

    choices = await cog.anime_autocomplete(make_interaction(), "title")

    assert len(choices) == 10 <= 25
    assert all(len(c.name) <= 100 and len(c.value) <= 100 for c in choices)
    assert choices[0].value == "id:0"
    assert all(isinstance(c, discord.app_commands.Choice) for c in choices)


async def test_autocomplete_is_silent_for_short_input(settings):
    cog, session = make_cog(lambda q, v: {"Page": {"media": []}}, settings)
    assert await cog.anime_autocomplete(make_interaction(), "a") == []
    assert session.calls == []  # too short: no request at all


async def test_autocomplete_failure_is_logged_and_offers_a_plain_search(settings, caplog):
    cog, _ = make_cog(lambda q, v: AniListUnavailable("down"), settings)
    with caplog.at_level(logging.WARNING, logger="kagari.cogs.lookup"):
        choices = await cog.anime_autocomplete(make_interaction(), "naruto")
    assert [(c.name, c.value) for c in choices] == [("🔎 Search for “naruto”", "naruto")]
    assert "AniListUnavailable" in caplog.text and "down" in caplog.text


async def test_autocomplete_says_why_when_the_request_budget_is_used_up(settings, caplog):
    cog, _ = make_cog(lambda q, v: AniListRateLimited(30), settings)
    with caplog.at_level(logging.WARNING, logger="kagari.cogs.lookup"):
        choices = await cog.anime_autocomplete(make_interaction(), "fri")
    assert len(choices) == 1 and choices[0].value == "fri"
    assert "AniListRateLimited" in caplog.text


async def test_autocomplete_with_no_matches_still_offers_a_search(settings):
    cog, _ = make_cog(lambda q, v: {"Page": {"media": []}}, settings)
    choices = await cog.anime_autocomplete(make_interaction(), "zzzqqq")
    assert [c.value for c in choices] == ["zzzqqq"]


async def test_the_fallback_choice_respects_discords_length_limits(settings):
    cog, _ = make_cog(lambda q, v: {"Page": {"media": []}}, settings)
    (choice,) = await cog.anime_autocomplete(make_interaction(), "x" * 100)
    assert len(choice.name) <= 100 and len(choice.value) <= 100


async def test_autocomplete_skips_results_without_an_id(settings):
    results = [{"title": {"romaji": "No id"}}, {"id": 5, "title": {"romaji": "Has id"}}]
    cog, _ = make_cog(lambda q, v: {"Page": {"media": results}}, settings)
    assert [c.value for c in await cog.anime_autocomplete(make_interaction(), "has")] == ["id:5"]


async def test_autocomplete_gives_up_when_discord_would_time_out(settings, monkeypatch):
    # Patch the namespace the cog's code really reads. Another test loads the cogs with
    # bot.load_extension, which leaves a second copy of the module in sys.modules, so
    # patching "the module" by name could change the wrong copy.
    monkeypatch.setitem(LookupCog.anime_autocomplete.__globals__, "AUTOCOMPLETE_TIMEOUT", 0.05)
    cog, _ = make_cog(lambda q, v: {"Page": {"media": []}}, settings)

    async def slow(_search):
        await asyncio.sleep(1)

    cog.bot.anilist.autocomplete = slow
    choices = await cog.anime_autocomplete(make_interaction(), "naruto")
    assert [c.value for c in choices] == ["naruto"]  # still something to pick


async def test_blank_title_is_rejected_without_calling_anilist(settings):
    cog, session = make_cog(lambda q, v: {"Media": make_media()}, settings)
    interaction = make_interaction()
    await cog.anime.callback(cog, interaction, "   ")
    assert session.calls == []
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
    interaction.response.defer.assert_not_awaited()


async def test_autocomplete_waits_for_three_letters(settings):
    cog, session = make_cog(lambda q, v: {"Page": {"media": []}}, settings)
    assert await cog.anime_autocomplete(make_interaction(), "ab ") == []
    assert session.calls == []
    await cog.anime_autocomplete(make_interaction(), "abc")
    assert len(session.calls) == 1


# ---------------------------------------------------------------- series info and the menu


def series_handler():
    """S1 -> S2 -> S3, plus a spin-off of S2. Asked for S2 by id, or the series by search."""
    shows = {
        1: media_with_relations(1, [edge("SEQUEL", 2, year=2022)]),
        2: media_with_relations(
            2,
            [
                edge("PREQUEL", 1, year=2021),
                edge("SEQUEL", 3, year=2023),
                edge("SPIN_OFF", 9, format="OVA", year=2022),
            ],
        ),
        3: media_with_relations(3, [edge("PREQUEL", 2, year=2022)]),
        9: media_with_relations(9, [edge("PARENT", 2, year=2022)]),
    }

    def handler(query, variables):
        if "id_in" in query:
            return {
                "Page": {
                    "media": [
                        {"id": i, "relations": shows[i]["relations"]} for i in variables["ids"]
                    ]
                }
            }
        return {"Media": shows[variables["id"]]}

    return handler


async def test_anime_result_shows_series_info_and_a_menu_of_related_shows(settings):
    cog, _ = make_cog(series_handler(), settings)
    interaction = make_interaction()

    await cog.anime.callback(cog, interaction, "id:2")

    sent = interaction.followup.send.call_args.kwargs
    fields = {f.name: f.value for f in sent["embed"].fields}
    assert fields["Series"].startswith("3 seasons")
    assert "1 spin-off / side story" in fields["Series"]
    assert "2. ▶ **Show 2**" in fields["Series order"]
    assert "**Spin-off:** Show 9" in fields["Related"]

    view = sent["view"]
    assert isinstance(view, RelatedView)
    assert [o.value for o in view.children[0].options] == ["1", "3", "9"]
    assert view.message is interaction.followup.send.return_value


async def test_a_show_with_nothing_related_gets_no_menu(settings):
    cog, _ = make_cog(lambda q, v: {"Media": make_media()}, settings)
    interaction = make_interaction()
    await cog.anime.callback(cog, interaction, "frieren")
    assert "view" not in interaction.followup.send.call_args.kwargs


def pick(view, media_id):
    view.children[0]._values = [str(media_id)]  # what Discord sends when someone chooses an option
    return view.children[0].callback


async def test_the_owner_picking_a_related_show_updates_their_message(settings):
    cog, _ = make_cog(series_handler(), settings)
    owner = make_interaction(user_id=42)
    await cog.anime.callback(cog, owner, "id:2")
    view = owner.followup.send.call_args.kwargs["view"]

    click = make_interaction(user_id=42)
    await pick(view, 3)(click)

    click.response.defer.assert_awaited_once()
    edit = click.edit_original_response.call_args.kwargs
    assert edit["embed"].title == "Show 3"  # the show that was picked from the menu
    assert isinstance(edit["view"], RelatedView) and edit["view"] is not view
    assert edit["view"].message is click.message
    click.followup.send.assert_not_awaited()


async def test_someone_else_picking_gets_a_private_copy_and_the_message_is_untouched(settings):
    cog, _ = make_cog(series_handler(), settings)
    owner = make_interaction(user_id=42)
    await cog.anime.callback(cog, owner, "id:2")
    view = owner.followup.send.call_args.kwargs["view"]

    stranger = make_interaction(user_id=7)
    await pick(view, 9)(stranger)

    stranger.edit_original_response.assert_not_awaited()
    kwargs = stranger.followup.send.call_args.kwargs
    assert kwargs["ephemeral"] is True
    assert isinstance(kwargs["view"], RelatedView)
    assert kwargs["view"].owner_id == 7  # their own copy has their own menu


async def test_a_failed_lookup_from_the_menu_is_reported_privately(settings):
    def handler(query, variables):
        if "id_in" in query:
            return {"Page": {"media": []}}
        return (
            AniListUnavailable("down")
            if variables["id"] == 3
            else series_handler()(query, variables)
        )

    cog, _ = make_cog(handler, settings)
    owner = make_interaction()
    await cog.anime.callback(cog, owner, "id:2")
    view = owner.followup.send.call_args.kwargs["view"]

    click = make_interaction()
    await pick(view, 3)(click)

    assert "isn't responding" in click.followup.send.call_args.args[0]
    assert click.followup.send.call_args.kwargs["ephemeral"] is True
    click.edit_original_response.assert_not_awaited()
    assert view.busy is False  # they can try again


async def test_a_second_pick_while_the_first_is_loading_is_ignored(settings):
    cog, session = make_cog(series_handler(), settings)
    owner = make_interaction()
    await cog.anime.callback(cog, owner, "id:2")
    view = owner.followup.send.call_args.kwargs["view"]
    before = len(session.calls)

    view.busy = True
    click = make_interaction()
    await pick(view, 3)(click)

    click.response.defer.assert_awaited_once()
    assert len(session.calls) == before


async def test_menu_stops_working_when_it_times_out(settings):
    cog, _ = make_cog(series_handler(), settings)
    owner = make_interaction()
    await cog.anime.callback(cog, owner, "id:2")
    view = owner.followup.send.call_args.kwargs["view"]
    await view.on_timeout()
    assert view.children[0].disabled
    view.message.edit.assert_awaited_once()


async def test_a_slow_request_keeps_running_so_the_next_try_gets_its_answer(settings, monkeypatch):
    globals_ = LookupCog.anime_autocomplete.__globals__
    monkeypatch.setitem(globals_, "AUTOCOMPLETE_TIMEOUT", 0.05)
    cog, _ = make_cog(lambda q, v: {"Page": {"media": []}}, settings)
    calls = []

    async def slow(search):
        calls.append(search)
        await asyncio.sleep(0.2)
        return [{"id": 1, "title": {"romaji": "Frieren"}, "seasonYear": 2023}]

    cog.bot.anilist.autocomplete = slow

    first = await cog.anime_autocomplete(make_interaction(), "fri")
    assert [c.value for c in first] == ["fri"]  # gave up waiting, offered a plain search

    monkeypatch.setitem(globals_, "AUTOCOMPLETE_TIMEOUT", 1.0)
    second = await cog.anime_autocomplete(make_interaction(), "FRI")  # same text, other case
    assert [c.value for c in second] == ["id:1"]
    assert calls == ["fri"]  # the first request was reused, not cancelled and repeated
    await asyncio.sleep(0)
    assert cog._suggestions == {}  # nothing left behind


async def test_a_failure_nobody_waited_for_is_not_reported_as_unhandled(
    settings, monkeypatch, caplog
):
    monkeypatch.setitem(LookupCog.anime_autocomplete.__globals__, "AUTOCOMPLETE_TIMEOUT", 0.05)
    cog, _ = make_cog(lambda q, v: {"Page": {"media": []}}, settings)

    async def slow_then_fail(_search):
        await asyncio.sleep(0.15)
        raise AniListUnavailable("boom")

    cog.bot.anilist.autocomplete = slow_then_fail
    with caplog.at_level(logging.DEBUG):
        await cog.anime_autocomplete(make_interaction(), "naruto")
        await asyncio.sleep(0.3)
    assert cog._suggestions == {}
    assert "never retrieved" not in caplog.text


async def test_simultaneous_keystrokes_for_the_same_text_make_one_request(settings):
    cog, session = make_cog(
        lambda q, v: {"Page": {"media": [{"id": 3, "title": {"romaji": "Three"}}]}}, settings
    )
    results = await asyncio.gather(
        *[cog.anime_autocomplete(make_interaction(), "thr") for _ in range(4)]
    )
    assert all([c.value for c in r] == ["id:3"] for r in results)
    assert len(session.calls) == 1


def catalog_with(*titles):
    catalog = Catalog()
    catalog._set_entries(
        [
            Entry.from_media({"id": i, "title": {"romaji": r, "english": e}, "seasonYear": 2020})
            for i, (r, e) in enumerate(titles, start=1)
        ]
    )
    return catalog


def live_page(*pairs):
    media = [{"id": i, "title": {"romaji": t}, "seasonYear": 2001} for i, t in pairs]
    return lambda q, v: {"Page": {"media": media}}


async def test_half_typed_title_is_found_even_though_anilist_cannot_find_it(settings):
    # "friere" is what AniList's own search could not find.
    catalog = catalog_with(("Sousou no Frieren", "Frieren: Beyond Journey's End"), ("Naruto", None))
    cog, _ = make_cog(live_page(), settings, catalog)  # AniList's search finds nothing
    for typed in ("fri", "friere", "frieren"):
        choices = await cog.anime_autocomplete(make_interaction(), typed)
        assert [(c.name, c.value) for c in choices][0] == (
            "Frieren: Beyond Journey's End (2020)",
            "id:1",
        )


async def test_with_few_local_matches_anilist_is_asked_too_and_duplicates_are_dropped(settings):
    catalog = catalog_with(("Naruto", None))  # 1 local match, below ENOUGH_LOCAL_MATCHES
    cog, session = make_cog(live_page((1, "Naruto"), (99, "Naruto Other")), settings, catalog)
    choices = await cog.anime_autocomplete(make_interaction(), "naruto")
    assert [c.value for c in choices] == ["id:1", "id:99"]  # local first, no repeat of id 1
    assert len(session.calls) == 1


async def test_enough_local_matches_means_no_anilist_request(settings):
    catalog = catalog_with(*[(f"Story {i}", None) for i in range(1, 8)])
    cog, session = make_cog(live_page((50, "Should Not Appear")), settings, catalog)
    choices = await cog.anime_autocomplete(make_interaction(), "story")
    assert len(choices) == 7 and "id:50" not in [c.value for c in choices]
    assert session.calls == []


async def test_local_matches_still_show_when_anilist_fails_or_is_slow(settings, monkeypatch):
    catalog = catalog_with(("Sousou no Frieren", "Frieren"))
    cog, _ = make_cog(lambda q, v: AniListUnavailable("down"), settings, catalog)
    choices = await cog.anime_autocomplete(make_interaction(), "friere")
    assert [c.value for c in choices] == ["id:1"]  # not just a "Search for" fallback

    monkeypatch.setitem(LookupCog.anime_autocomplete.__globals__, "AUTOCOMPLETE_TIMEOUT", 0.05)

    async def slow(_search):
        await asyncio.sleep(1)

    cog.bot.anilist.autocomplete = slow
    assert [c.value for c in await cog.anime_autocomplete(make_interaction(), "friere")] == ["id:1"]


async def test_nothing_local_and_nothing_live_offers_a_plain_search(settings):
    catalog = catalog_with(("Naruto", None))
    cog, _ = make_cog(live_page(), settings, catalog)
    choices = await cog.anime_autocomplete(make_interaction(), "zzzzz")
    assert [c.value for c in choices] == ["zzzzz"]


async def test_all_matches_up_to_25_are_offered(settings):
    # Only 10 used to be shown; Discord can show 25 (with a scrollbar).
    catalog = catalog_with(*((f"Fate Story {n}", None) for n in range(40)))
    cog, session = make_cog(live_page(), settings, catalog)
    choices = await cog.anime_autocomplete(make_interaction(), "fate")
    assert len(choices) == 25
    assert len({c.value for c in choices}) == 25
    assert session.calls == []  # plenty of local matches, so AniList is not asked


async def test_text_without_letters_or_digits_does_not_call_anilist(settings):
    cog, session = make_cog(live_page((1, "Naruto")), settings, catalog_with(("Naruto", None)))
    choices = await cog.anime_autocomplete(make_interaction(), "🔥🔥🔥")
    assert [(c.name, c.value) for c in choices] == [("🔎 Search for “🔥🔥🔥”", "🔥🔥🔥")]
    assert session.calls == []


async def test_japanese_text_still_goes_to_anilist(settings):
    cog, session = make_cog(live_page((1, "Shingeki no Kyojin")), settings, catalog_with())
    choices = await cog.anime_autocomplete(make_interaction(), "進撃の巨人")
    assert len(session.calls) == 1
    assert [c.value for c in choices] == ["id:1"]


async def test_two_digits_are_enough_to_search_for_a_numbered_title(settings):
    catalog = catalog_with(("86 Eighty-Six", None), ("91 Days", None), ("Naruto", None))
    cog, _ = make_cog(live_page(), settings, catalog)
    assert [c.value for c in await cog.anime_autocomplete(make_interaction(), "86")] == ["id:1"]
    assert [c.value for c in await cog.anime_autocomplete(make_interaction(), " 91 ")] == ["id:2"]


async def test_one_digit_or_letters_with_a_digit_still_wait_for_more(settings):
    cog, session = make_cog(live_page(), settings, catalog_with(("86 Eighty-Six", None)))
    for typed in ("8", "a1", "k "):
        assert await cog.anime_autocomplete(make_interaction(), typed) == [], typed
    assert session.calls == []

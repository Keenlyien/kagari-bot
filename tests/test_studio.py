import asyncio

import discord
import pytest

from kagari.anilist import AniListUnavailable
from kagari.cogs.studio import (
    CARDS_PER_PAGE,
    FALLBACK_STUDIOS,
    MAX_MENU_OPTIONS,
    POOL_RETRY_AFTER,
    SUGGESTION_COUNT,
    MatchSelect,
    PageButton,
    ShowSelect,
    SortButton,
    StudioCog,
    StudioView,
    build_card,
    not_found_message,
    page_count,
    rank_matches,
    show_option_description,
)
from tests.conftest import FakeResponse, make_bot, make_client, make_interaction, make_media

# ---------------------------------------------------------------- sample data


def show(id, popularity=0, title=None, **overrides):
    title = title or f"Show {id}"
    return make_media(
        id, popularity=popularity, title={"english": title, "romaji": title}, **overrides
    )


def studio_data(shows, id=7, name="Studio Seven", favourites=1234):
    return {
        "id": id,
        "name": name,
        "siteUrl": f"https://anilist.co/studio/{id}",
        "favourites": favourites,
        "shows": shows,
    }


def found(id, name, favourites=0, **extra):
    return {"id": id, "name": name, "favourites": favourites, "isAnimationStudio": True} | extra


class FakeAniList:
    """Answers get_studio from a dict {(studio id, sort): studio} and records the calls."""

    def __init__(self, studios, fail=None):
        self.studios = studios
        self.fail = fail
        self.calls = []

    async def get_studio(self, studio_id, sort="POPULARITY"):
        self.calls.append((studio_id, sort))
        if self.fail:
            raise self.fail
        return self.studios[(studio_id, sort)]


class FakeLookup:
    def __init__(self):
        self.rendered = []

    async def render(self, media, viewer_id):
        self.rendered.append((media["id"], viewer_id))
        return discord.Embed(title="full card"), None


def make_view(count=12, matches=None, owner_id=42, anilist=None, studios=None):
    shows = [show(i + 1, 1000 - i) for i in range(count)]
    studio = studio_data(shows)
    matches = matches if matches is not None else [found(7, "Studio Seven", 50)]
    cog = type("FakeCog", (), {})()
    cog.bot = type("FakeBot", (), {})()
    cog.bot.anilist = anilist or FakeAniList(studios or {})
    cog.bot.get_cog = lambda name: None

    async def render_show(media_id, viewer_id):
        media = await cog.bot.anilist.get_by_id(media_id)
        return discord.Embed(title=media["title"]["english"]), None

    cog.render_show = render_show
    return StudioView(cog, owner_id, matches, studio)


def kinds(view):
    return [type(child).__name__ for child in view.children]


# ---------------------------------------------------------------- finding the studio


def test_rank_matches_puts_the_exact_name_first_then_the_most_favourited():
    studios = [
        found(1, "Bones Film", 500),
        found(2, "Bones", 100),
        found(3, "Studio Bones Two", 900),
        found(4, "Unrelated Bonesy", 5000),
    ]
    assert [s["id"] for s in rank_matches("bones", studios)] == [2, 3, 1, 4]
    assert [s["id"] for s in rank_matches("BONES", studios)][0] == 2  # case does not matter


def test_rank_matches_drops_repeats_keeps_ai_list_order_for_ties_and_caps_at_25():
    studios = [found(1, "Alpha"), found(1, "Alpha"), found(2, "Alpha Two"), found(3, "Alpha Tre")]
    assert [s["id"] for s in rank_matches("alpha", studios)] == [1, 2, 3]
    many = [found(i, f"Name {i}", i) for i in range(1, 60)]
    ranked = rank_matches("name", many)
    assert len(ranked) == MAX_MENU_OPTIONS == 25
    assert ranked[0]["id"] == 59  # the most favourited


def test_rank_matches_understands_punctuation_and_missing_favourites():
    studios = [found(1, "P.A. Works", None), found(2, "A-1 Pictures")]
    assert rank_matches("pa works", studios)[0]["id"] == 1
    assert rank_matches("a 1 pictures", studios)[0]["id"] == 2


def test_not_found_message_defuses_mentions_and_markdown():
    text = not_found_message("@everyone *x*")
    assert "couldn't find" in text and "\\*x\\*" in text and "@​everyone" in text
    assert len(not_found_message("y" * 500)) < 300


# ---------------------------------------------------------------- the card


def test_card_shows_rank_format_episodes_status_score_and_genres():
    card = build_card(show(1, 1, "Frieren", status="RELEASING"), 3)
    assert card.title == "Frieren"
    assert card.url == "https://anilist.co/anime/1"
    assert card.thumbnail.url == "https://img.example/cover.jpg"
    assert card.color.value == 0xE4A15D
    assert "**#3** by popularity" in card.description
    assert "📺 TV · 28 eps" in card.description
    assert "⭐ 9.1/10" in card.description


def test_card_says_which_order_the_rank_belongs_to():
    assert "**#1** by score" in build_card(show(1), 1, "SCORE").description
    assert "**#1** by release date" in build_card(show(1), 1, "NEWEST").description
    assert "**#1** by popularity" in build_card(show(1), 1, "nonsense").description


def test_card_copes_with_a_show_that_has_almost_nothing():
    card = build_card({"id": 9, "title": {}}, 1)
    assert card.title == "Unknown title" and card.url is None and card.thumbnail.url is None
    assert "**#1**" in card.description


def test_the_dropdown_description_is_format_and_year():
    assert show_option_description(show(1, format="MOVIE", startDate={"year": 2019})) == (
        "Movie · 2019"
    )
    assert show_option_description({"format": "TV_SHORT"}) == "TV Short"
    assert show_option_description({"startDate": {"year": 2020}}) == "2020"
    assert show_option_description({}) is None


@pytest.mark.parametrize(("total", "pages"), [(0, 1), (1, 1), (5, 1), (6, 2), (25, 5)])
def test_page_count(total, pages):
    assert page_count(total) == pages


# ---------------------------------------------------------------- the view


def test_a_long_list_has_paging_sort_show_and_match_controls():
    view = make_view(25, matches=[found(7, "Studio Seven"), found(8, "Other")])
    assert view.pages == 5 and CARDS_PER_PAGE == 5
    assert kinds(view) == [
        "PageButton",
        "Button",
        "PageButton",
        "SortButton",
        "ShowSelect",
        "MatchSelect",
    ]
    previous, indicator, following = view.children[:3]
    assert previous.disabled and not following.disabled and indicator.disabled
    assert indicator.label == "1 / 5"
    assert view.children[3].label == "Sort: Popularity"


def test_a_short_list_has_no_paging_buttons():
    view = make_view(3)
    assert kinds(view) == ["SortButton", "ShowSelect"]


def test_a_single_show_has_no_sort_button_and_no_shows_has_no_dropdown():
    assert kinds(make_view(1)) == ["ShowSelect"]
    empty = make_view(0)
    assert kinds(empty) == [] and empty.has_controls is False
    assert "view" not in empty.payload()


def test_other_matches_leave_out_the_shown_studio_and_come_most_favourited_first():
    matches = [found(7, "Studio Seven", 999)] + [found(i, f"Other {i}", i) for i in range(10, 50)]
    menu = next(c for c in make_view(3, matches=matches).children if isinstance(c, MatchSelect))
    values = [int(o.value) for o in menu.options]
    assert len(values) == 25 and 7 not in values
    assert values[:3] == [49, 48, 47]
    assert menu.options[0].description == "❤️ 49 favourites"
    assert "(25)" in menu.placeholder


def test_a_match_without_favourites_has_no_description():
    menu = next(
        c
        for c in make_view(3, matches=[found(8, "Other", None), found(7, "X")]).children
        if isinstance(c, MatchSelect)
    )
    assert menu.options[0].description is None


def test_the_show_dropdown_lists_the_shows_of_the_current_page():
    view = make_view(12)
    menu = next(c for c in view.children if isinstance(c, ShowSelect))
    assert [int(o.value) for o in menu.options] == [1, 2, 3, 4, 5]
    assert menu.options[0].description == "TV · 2023"
    view.page = 2
    view._rebuild()
    menu = next(c for c in view.children if isinstance(c, ShowSelect))
    assert [int(o.value) for o in menu.options] == [11, 12]


def test_heading_names_the_studio_order_page_and_favourites():
    view = make_view(12)
    text = view.content()
    assert "🎬 **Studio Seven**" in text and "top 12 by popularity" in text
    assert "page 1/3" in text and "❤️ 1,234 favourites" in text
    assert "main studio" in text and "movies, OVA and ONA" in text
    view.sort = "NEWEST"
    assert "top 12 by release date" in view.content()


def test_heading_without_favourites_and_with_a_markdown_name():
    view = make_view(2)
    view.studio = studio_data(view.shows, name="*Odd* _name_", favourites=None)
    text = view.content()
    assert "favourites" not in text and "\\*Odd\\*" in text


def test_a_studio_without_shows_says_so():
    text = make_view(0).content()
    assert "No TV, movie, OVA or ONA shows" in text and "Studio Seven" in text


def test_embeds_follow_the_page_and_keep_ranks_going():
    view = make_view(12)
    assert [e.title for e in view.embeds()] == [f"Show {i}" for i in range(1, 6)]
    view.page = 2
    cards = view.embeds()
    assert [e.title for e in cards] == ["Show 11", "Show 12"]
    assert "**#11**" in cards[0].description


async def test_only_the_person_who_asked_can_use_the_controls():
    view = make_view(owner_id=42)
    stranger = make_interaction(user_id=7)
    assert await view.interaction_check(stranger) is False
    assert stranger.response.send_message.call_args.kwargs["ephemeral"] is True
    assert await view.interaction_check(make_interaction(user_id=42)) is True


async def test_next_and_previous_move_one_page_and_stop_at_the_ends():
    view = make_view(12)
    interaction = make_interaction()
    await view.go(interaction, 1)
    assert view.page == 1
    sent = interaction.response.edit_message.call_args.kwargs
    assert sent["embeds"][0].title == "Show 6" and sent["view"] is view
    assert "page 2/3" in sent["content"]
    await view.go(make_interaction(), 5)
    assert view.page == 2 and view.children[2].disabled  # Next is off on the last page
    await view.go(make_interaction(), -9)
    assert view.page == 0 and view.children[0].disabled


async def test_the_page_buttons_call_the_view(monkeypatch):
    view = make_view(12)
    seen = []

    async def go(interaction, step):
        seen.append(step)

    async def switch_sort(interaction):
        seen.append("sort")

    view.go, view.switch_sort = go, switch_sort
    buttons = [c for c in view.children if isinstance(c, (PageButton, SortButton))]
    for button in buttons:
        await button.callback(make_interaction())
    assert seen == [-1, 1, "sort"]


async def test_the_sort_button_cycles_popularity_score_newest_and_asks_anilist_each_time():
    shows_by_sort = {
        sort: [show(i, 10 - i, f"{sort} {i}") for i in range(1, 8)]
        for sort in ("POPULARITY", "SCORE", "NEWEST")
    }
    studios = {(7, sort): studio_data(shows) for sort, shows in shows_by_sort.items()}
    anilist = FakeAniList(studios)
    view = make_view(12, anilist=anilist)
    view.page = 1
    seen = []
    for expected in ("SCORE", "NEWEST", "POPULARITY"):
        interaction = make_interaction()
        await view.switch_sort(interaction)
        seen.append(view.sort)
        assert view.page == 0  # a new order starts again from the top
        sent = interaction.edit_original_response.call_args.kwargs
        assert sent["embeds"][0].title == f"{expected} 1"
        interaction.response.defer.assert_awaited_once()
    assert seen == ["SCORE", "NEWEST", "POPULARITY"]
    assert anilist.calls == [(7, "SCORE"), (7, "NEWEST"), (7, "POPULARITY")]
    assert [c.label for c in view.children if isinstance(c, SortButton)] == ["Sort: Popularity"]


async def test_a_failed_sort_keeps_the_view_as_it_was_and_tells_only_the_owner():
    view = make_view(12, anilist=FakeAniList({}, fail=AniListUnavailable("down")))
    view.page = 1
    interaction = make_interaction()
    await view.switch_sort(interaction)
    assert view.sort == "POPULARITY" and view.page == 1
    interaction.edit_original_response.assert_not_awaited()
    sent = interaction.followup.send.call_args
    assert "isn't responding" in sent.args[0] and sent.kwargs["ephemeral"] is True
    assert view.busy is False


async def test_picking_another_studio_shows_it_in_the_current_order():
    other = studio_data(
        [show(50 + i, 5, f"Other show {i}") for i in range(12)], id=8, name="Other Studio"
    )
    anilist = FakeAniList({(8, "SCORE"): other})
    view = make_view(12, matches=[found(7, "Studio Seven", 5), found(8, "Other Studio", 9)])
    view.cog.bot.anilist = anilist
    view.sort, view.page = "SCORE", 2
    interaction = make_interaction()
    await view.pick_studio(interaction, 8)
    assert anilist.calls == [(8, "SCORE")]
    assert view.studio["name"] == "Other Studio" and view.page == 0
    sent = interaction.edit_original_response.call_args.kwargs
    assert sent["embeds"][0].title == "Other show 0" and "Other Studio" in sent["content"]
    # the studio left behind is now the one offered as another match
    menu = next(c for c in view.children if isinstance(c, MatchSelect))
    assert [int(o.value) for o in menu.options] == [7]


async def test_picking_a_studio_that_fails_changes_nothing():
    view = make_view(12, anilist=FakeAniList({}, fail=AniListUnavailable("down")))
    interaction = make_interaction()
    await view.pick_studio(interaction, 8)
    assert view.studio["id"] == 7
    interaction.edit_original_response.assert_not_awaited()
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True


async def test_picking_a_studio_without_shows_keeps_the_other_matches_to_go_back():
    empty = studio_data([], id=8, name="Empty Studio")
    view = make_view(
        12,
        matches=[found(7, "Studio Seven"), found(8, "Empty Studio")],
        anilist=FakeAniList({(8, "POPULARITY"): empty}),
    )
    interaction = make_interaction()
    await view.pick_studio(interaction, 8)
    assert kinds(view) == ["MatchSelect"]
    sent = interaction.edit_original_response.call_args.kwargs
    assert sent["embeds"] == [] and "No TV" in sent["content"] and sent["view"] is view


async def test_a_second_action_while_one_is_loading_is_ignored():
    view = make_view(12)
    view.busy = True
    for action in (
        view.switch_sort,
        lambda i: view.pick_studio(i, 8),
        lambda i: view.open_show(i, 3),
    ):
        interaction = make_interaction()
        await action(interaction)
        interaction.response.defer.assert_awaited_once()
        interaction.edit_original_response.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()
    assert view.busy is True  # whoever set it is still working


async def test_opening_a_show_sends_its_full_card_privately_and_leaves_the_studio_alone():
    class WithShow(FakeAniList):
        async def get_by_id(self, media_id):
            return show(media_id, title="Opened")

    view = make_view(12, anilist=WithShow({}))
    interaction = make_interaction()
    await view.open_show(interaction, 3)
    sent = interaction.followup.send.call_args.kwargs
    assert sent["embed"].title == "Opened" and sent["ephemeral"] is True
    assert "view" not in sent
    interaction.edit_original_response.assert_not_awaited()
    assert view.busy is False


async def test_opening_a_show_that_fails_says_so_privately():
    class Failing(FakeAniList):
        async def get_by_id(self, media_id):
            raise AniListUnavailable("down")

    view = make_view(12, anilist=Failing({}))
    interaction = make_interaction()
    await view.open_show(interaction, 3)
    sent = interaction.followup.send.call_args
    assert "isn't responding" in sent.args[0] and sent.kwargs["ephemeral"] is True
    assert view.busy is False


async def test_the_dropdowns_call_the_right_view_methods(monkeypatch):
    view = make_view(3, matches=[found(7, "A"), found(8, "B")])
    seen = []

    async def pick_studio(interaction, studio_id):
        seen.append(("studio", studio_id))

    async def open_show(interaction, media_id):
        seen.append(("show", media_id))

    view.pick_studio, view.open_show = pick_studio, open_show
    monkeypatch.setattr(discord.ui.Select, "values", property(lambda self: ["77"]))
    for item in view.children:
        if isinstance(item, discord.ui.Select):
            await item.callback(make_interaction())
    assert sorted(seen) == [("show", 77), ("studio", 77)]


async def test_timeout_disables_the_controls():
    view = make_view(12)
    view.message = make_interaction().followup.send.return_value
    await view.on_timeout()
    assert all(child.disabled for child in view.children)
    view.message.edit.assert_awaited_once()
    await make_view(12).on_timeout()  # never sent: nothing to edit, and no error


async def test_a_full_page_of_huge_cards_stays_under_discords_limits():
    shows = [
        show(
            i,
            i,
            "T" * 300,
            genres=["G" * 40] * 3,
            coverImage={"large": "https://img.example/c.jpg", "color": "#112233"},
        )
        for i in range(1, 26)
    ]
    view = make_view(0)
    view.studio = studio_data(shows, name="N" * 300)
    view._show(view.studio)
    payload = view.payload()
    assert len(payload["embeds"]) <= 10
    total = sum(len(e) for e in payload["embeds"]) + len(payload["content"])
    assert total <= 6000 and len(payload["content"]) <= 2000
    assert all(len(e.title) <= 256 for e in payload["embeds"])


# ---------------------------------------------------------------- the command


def make_cog(settings, studios, shows=None):
    """A cog whose AniList knows studios {id: (name, favourites, [shows])}."""

    def handler(query, variables):
        if "search" in variables:
            term = variables["search"].casefold()
            hits = [
                {
                    "id": id,
                    "name": name,
                    "favourites": fav,
                    "isAnimationStudio": True,
                }
                for id, (name, fav, _) in studios.items()
                if term in name.casefold()
            ]
            return {"Page": {"studios": hits}}
        if "sort" in variables and variables.get("id") in studios:
            name, fav, items = studios[variables["id"]]
            return {
                "Studio": {
                    "id": variables["id"],
                    "name": name,
                    "siteUrl": None,
                    "favourites": fav,
                    "media": {"nodes": items},
                }
            }
        if variables.get("id") in (shows or {}):
            return {"Media": shows[variables["id"]]}
        return FakeResponse(404, {"errors": [{"status": 404, "message": "Not Found"}]})

    client, session, _ = make_client(handler)
    return StudioCog(make_bot(client, settings)), session


async def run(cog, name, user_id=42):
    interaction = make_interaction(user_id)
    await cog.studio.callback(cog, interaction, name)
    return interaction


async def test_a_studio_comes_back_as_cards_with_controls(settings):
    items = [show(i, 100 - i, f"Show {i}") for i in range(1, 9)]
    cog, session = make_cog(settings, {7: ("Studio Seven", 50, items), 8: ("Seven Two", 5, [])})
    interaction = await run(cog, "seven")
    interaction.response.defer.assert_awaited_once()
    sent = interaction.followup.send.call_args.kwargs
    view = sent["view"]
    assert isinstance(view, StudioView) and view.studio["id"] == 7
    assert [e.title for e in sent["embeds"]] == [f"Show {i}" for i in range(1, 6)]
    assert "Studio Seven" in sent["content"] and sent["allowed_mentions"].everyone is False
    assert view.message is interaction.followup.send.return_value
    assert any(isinstance(c, MatchSelect) for c in view.children)  # "Seven Two" matched too
    assert len(session.calls) == 2  # one search, one studio


async def test_the_best_name_match_is_shown_first(settings):
    cog, _ = make_cog(
        settings,
        {
            1: ("Bones Film", 900, [show(1, title="Film show")]),
            2: ("Bones", 10, [show(2, title="Bones show")]),
        },
    )
    sent = (await run(cog, "bones")).followup.send.call_args.kwargs
    assert sent["embeds"][0].title == "Bones show"


async def test_an_unknown_studio_is_explained_without_controls(settings):
    cog, _ = make_cog(settings, {7: ("Studio Seven", 50, [show(1)])})
    interaction = await run(cog, "@everyone nothing")
    text = interaction.followup.send.call_args.args[0]
    assert "couldn't find an animation studio" in text and "@​everyone" in text
    assert "view" not in interaction.followup.send.call_args.kwargs


async def test_a_studio_that_vanishes_between_search_and_load_counts_as_not_found(settings):
    def handler(query, variables):
        if "search" in variables:
            return {"Page": {"studios": [found(7, "Ghost")]}}
        return {"Studio": None}

    client, _, _ = make_client(handler)
    cog = StudioCog(make_bot(client, settings))
    interaction = await run(cog, "ghost")
    assert "couldn't find" in interaction.followup.send.call_args.args[0]


async def test_a_studio_alone_without_shows_has_no_controls_and_says_so(settings):
    cog, _ = make_cog(settings, {7: ("Quiet Studio", 1, [])})
    sent = (await run(cog, "quiet")).followup.send.call_args.kwargs
    assert "No TV" in sent["content"] and sent["embeds"] == []
    assert "view" not in sent


async def test_adult_and_non_show_formats_never_appear(settings):
    items = [
        show(1, 5, "Safe"),
        show(2, 9, "Adult", isAdult=True),
        show(3, 8, "Clip", format="MUSIC"),
    ]
    cog, _ = make_cog(settings, {7: ("Studio Seven", 1, items)})
    sent = (await run(cog, "seven")).followup.send.call_args.kwargs
    assert [e.title for e in sent["embeds"]] == ["Safe"]


async def test_blank_names_are_refused_privately(settings):
    cog, session = make_cog(settings, {})
    for name in ("   ", "!!!"):
        interaction = await run(cog, name)
        assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
        interaction.response.defer.assert_not_awaited()
    assert session.calls == []


async def test_repeating_a_search_reuses_the_cached_answers(settings):
    cog, session = make_cog(settings, {7: ("Studio Seven", 1, [show(1)])})
    await run(cog, "seven")
    await run(cog, "seven")
    assert len(session.calls) == 2


async def test_an_anilist_failure_reaches_the_bots_error_handler(settings):
    client, _, _ = make_client(lambda q, v: FakeResponse(503, {}))
    cog = StudioCog(make_bot(client, settings))
    with pytest.raises(AniListUnavailable):
        await run(cog, "seven")


async def test_opening_a_show_uses_the_card_of_anime_when_it_is_available(settings):
    cog, _ = make_cog(settings, {7: ("Studio Seven", 1, [show(1)])}, shows={1: show(1)})
    lookup = FakeLookup()
    cog.bot.get_cog = lambda name: lookup if name == "LookupCog" else None
    embed, view = await cog.render_show(1, 42)
    assert embed.title == "full card" and view is None
    assert lookup.rendered == [(1, 42)]


async def test_without_the_anime_cog_a_plain_card_is_used(settings):
    cog, _ = make_cog(
        settings, {7: ("Studio Seven", 1, [show(1)])}, shows={1: show(1, title="Plain")}
    )
    embed, view = await cog.render_show(1, 42)
    assert embed.title == "Plain" and view is None


def test_the_command_describes_its_box():
    assert isinstance(StudioCog.studio, discord.app_commands.Command)
    params = {p.name: p for p in StudioCog.studio.parameters}
    assert list(params) == ["name"] and 1 <= len(params["name"].description) <= 100


# ---------------------------------------------------------------- suggestions


class PoolAniList:
    """Answers popular_studios from pages of studio names; can fail or wait on a gate."""

    def __init__(self, pages, fail=None, gate=None):
        self.pages = pages
        self.fail = fail
        self.gate = gate
        self.calls = []

    async def popular_studios(self, page):
        self.calls.append(page)
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise self.fail
        names = self.pages[page - 1]
        studios = [{"id": hash((page, n)) % 10**6, "name": n} for n in names]
        return studios, page < len(self.pages)


def names_page(prefix, count):
    return [f"{prefix} {i:03d}" for i in range(count)]


def pool_cog(settings, pages=None, **kwargs):
    pages = pages if pages is not None else [names_page("Studio", 50), names_page("Other", 50)]
    anilist = PoolAniList(pages, **kwargs)
    return StudioCog(make_bot(anilist, settings)), anilist


async def test_with_nothing_typed_25_random_studios_are_suggested_each_time(settings):
    cog, anilist = pool_cog(settings)
    runs = [[c.value for c in await cog.suggest("")] for _ in range(6)]
    pool = set(names_page("Studio", 50) + names_page("Other", 50))
    for run_ in runs:
        assert len(run_) == SUGGESTION_COUNT == 25 and len(set(run_)) == 25
        assert set(run_) <= pool
    assert len({tuple(sorted(r)) for r in runs}) > 1  # a different 25 almost every time
    assert len({tuple(r) for r in runs}) > 1
    assert anilist.calls == [1, 2]  # the list is fetched once, then reused


async def test_the_choices_are_the_studio_names_themselves(settings):
    cog, _ = pool_cog(settings, pages=[["MAPPA", "Kyoto Animation"]])
    choices = await cog.suggest("   ")
    assert sorted((c.name, c.value) for c in choices) == [
        ("Kyoto Animation", "Kyoto Animation"),
        ("MAPPA", "MAPPA"),
    ]


async def test_a_short_list_is_suggested_whole(settings):
    cog, _ = pool_cog(settings, pages=[["A", "B", "C"]])
    assert sorted(c.value for c in await cog.suggest("")) == ["A", "B", "C"]


async def test_typing_narrows_the_suggestions_to_matching_studios(settings):
    cog, _ = pool_cog(settings, pages=[["Bones", "Studio Bones Two", "MAPPA", "Madhouse"]])
    values = [c.value for c in await cog.suggest("bones")]
    assert values[:2] == ["Bones", "Studio Bones Two"]  # names that start with it come first
    assert values == ["Bones", "Studio Bones Two"]  # an exact match needs no "search for" choice
    values = [c.value for c in await cog.suggest("ma")]
    assert values[:2] == ["MAPPA", "Madhouse"] and len(values) == 3
    assert values[2] == "ma"  # a studio that is not listed can still be searched for


async def test_typed_matches_keep_the_most_favourited_first_and_stop_at_25(settings):
    cog, _ = pool_cog(settings, pages=[names_page("Alpha", 50)])
    choices = await cog.suggest("alpha")
    assert [c.value for c in choices] == names_page("Alpha", 25)  # list order = most favourited


async def test_text_that_matches_nothing_falls_back_to_a_search_choice(settings):
    cog, _ = pool_cog(settings)
    choices = await cog.suggest("zzzzqqq")
    assert [c.value for c in choices] == ["zzzzqqq"] and "Search for" in choices[0].name


async def test_symbols_only_are_not_matched_against_anything(settings):
    cog, anilist = pool_cog(settings)
    choices = await cog.suggest("!!!")
    assert [c.value for c in choices] == ["!!!"]
    assert anilist.calls == []  # nothing to look up


async def test_the_list_keeps_100_unique_names_from_at_most_3_pages(settings):
    pages = [
        names_page("A", 50),
        ["a 000"] + names_page("B", 49),  # a repeat, whatever its case
        names_page("C", 50),
        names_page("D", 50),
    ]
    cog, anilist = pool_cog(settings, pages=pages)
    await cog.suggest("")
    assert anilist.calls == [1, 2, 3]
    assert len(cog._pool) == 100 and cog._pool[:2] == ["A 000", "A 001"]
    assert len({n.casefold() for n in cog._pool}) == 100
    assert cog._pool.count("a 000") == 0


async def test_concurrent_suggestions_share_one_fetch(settings):
    cog, anilist = pool_cog(settings)
    await asyncio.gather(*(cog.suggest("") for _ in range(5)))
    assert anilist.calls == [1, 2]


async def test_when_anilist_fails_a_built_in_list_is_suggested_and_retried_later(
    settings, monkeypatch
):
    cog, anilist = pool_cog(settings, fail=AniListUnavailable("down"))
    clock = [1000.0]
    monkeypatch.setattr("kagari.cogs.studio.time.monotonic", lambda: clock[0])
    values = [c.value for c in await cog.suggest("")]
    assert len(values) == 25 and set(values) <= set(FALLBACK_STUDIOS)
    await cog.suggest("")  # within the wait: AniList is not asked again
    assert anilist.calls == [1]
    clock[0] += POOL_RETRY_AFTER + 1
    anilist.fail = None
    await cog.suggest("")
    assert anilist.calls == [1, 1, 2]
    assert set(c.value for c in await cog.suggest("")) <= set(cog._pool)


async def test_the_built_in_list_can_be_searched_too(settings):
    cog, _ = pool_cog(settings, fail=AniListUnavailable("down"))
    assert [c.value for c in await cog.suggest("kyoto")][0] == "Kyoto Animation"


async def test_a_slow_fetch_is_not_waited_for_but_finishes_for_the_next_keystroke(
    settings, monkeypatch
):
    monkeypatch.setattr("kagari.cogs.studio.SUGGESTION_TIMEOUT", 0.05)
    gate = asyncio.Event()
    cog, anilist = pool_cog(settings, pages=[["Slow Studio"]], gate=gate)
    first = [c.value for c in await cog.suggest("")]
    assert set(first) <= set(FALLBACK_STUDIOS)  # answered in time with the built-in list
    gate.set()
    await asyncio.sleep(0.05)
    assert [c.value for c in await cog.suggest("")] == ["Slow Studio"]
    assert anilist.calls == [1]  # the one fetch kept running and was reused


def test_the_built_in_list_has_enough_valid_names():
    assert len(FALLBACK_STUDIOS) >= 25
    assert len({n.casefold() for n in FALLBACK_STUDIOS}) == len(FALLBACK_STUDIOS)
    assert all(1 <= len(n) <= 100 for n in FALLBACK_STUDIOS)


async def test_the_name_box_uses_these_suggestions(settings):
    cog, _ = pool_cog(settings, pages=[["MAPPA"]])
    choices = await cog.studio_autocomplete(make_interaction(), "")
    assert [c.value for c in choices] == ["MAPPA"]
    assert StudioCog.studio.parameters[0].autocomplete is True


async def test_a_suggested_name_finds_that_studio(settings):
    items = [show(1, 5, "Only show")]

    def handler(query, variables):
        if "search" in variables:
            return {"Page": {"studios": [found(7, "Kyoto Animation", 9)]}}
        return {
            "Studio": {
                "id": 7,
                "name": "Kyoto Animation",
                "siteUrl": None,
                "favourites": 9,
                "media": {"nodes": items},
            }
        }

    client, session, _ = make_client(handler)
    cog = StudioCog(make_bot(client, settings))
    sent = (await run(cog, "Kyoto Animation")).followup.send.call_args.kwargs
    assert "Kyoto Animation" in sent["content"]
    assert session.calls[0]["variables"] == {"search": "Kyoto Animation"}


async def test_the_same_name_in_another_case_is_listed_once(settings):
    cog, _ = pool_cog(settings, pages=[["mappa", "MAPPA", "Mappa", "Bones"]])
    await cog.suggest("")
    assert cog._pool == ["mappa", "Bones"]


async def test_the_list_is_fetched_again_after_a_day(settings, monkeypatch):
    from kagari.cogs.studio import POOL_MAX_AGE

    cog, anilist = pool_cog(settings, pages=[["Alpha"]])
    clock = [5000.0]
    monkeypatch.setattr("kagari.cogs.studio.time.monotonic", lambda: clock[0])
    await cog.suggest("")
    clock[0] += POOL_MAX_AGE - 1
    await cog.suggest("")
    assert anilist.calls == [1]
    clock[0] += 2
    await cog.suggest("")
    assert anilist.calls == [1, 1]

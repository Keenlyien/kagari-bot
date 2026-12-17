from unittest.mock import AsyncMock

from kagari.anilist import AniListUnavailable
from kagari.cogs.top import (
    CARDS_PER_PAGE,
    FORMAT_CHOICES,
    SORTS,
    TopCog,
    TopView,
    build_card,
    empty_message,
    filter_text,
    next_sort,
    page_count,
)
from tests.conftest import make_bot, make_client, make_interaction, make_media


def show(id, **overrides):
    overrides.setdefault("title", {"english": f"Show {id}", "romaji": f"Show {id}"})
    return make_media(id, **overrides)


def shows(count=10):
    return [show(i) for i in range(1, count + 1)]


def make_view(count=10, owner_id=42, anilist=None, **kwargs):
    return TopView(anilist, owner_id, shows(count), **kwargs)


def test_page_count_and_the_sort_cycle():
    assert [page_count(n) for n in (0, 1, 5, 6, 10)] == [1, 1, 1, 2, 2]
    assert [next_sort(s) for s in SORTS] == ["POPULARITY", "TRENDING", "SCORE"]
    assert next_sort("nonsense") == "SCORE"


def test_the_format_choices_are_tv_movie_ova_ona():
    assert [(c.name, c.value) for c in FORMAT_CHOICES] == [
        ("TV", "TV"),
        ("Movie", "MOVIE"),
        ("OVA", "OVA"),
        ("ONA", "ONA"),
    ]


def test_card_says_which_ranking_the_rank_belongs_to():
    media = show(1, title={"english": "Frieren"})
    assert "🏅 **#3** by score" in build_card(media, 3, "SCORE").description
    assert "**#3** by popularity" in build_card(media, 3, "POPULARITY").description
    assert "**#3** trending now" in build_card(media, 3, "TRENDING").description
    card = build_card(media, 3, "SCORE")
    assert card.title == "Frieren" and card.url == "https://anilist.co/anime/1"
    assert card.thumbnail.url == "https://img.example/cover.jpg"
    assert "📺 TV · 28 eps" in card.description and "⭐ 9.1/10" in card.description


def test_card_copes_with_missing_data():
    card = build_card({"id": 1}, 1, "SCORE")
    assert card.title == "Unknown title" and card.url is None


def test_filter_text():
    assert filter_text(None, None) == ""
    assert filter_text("Action", None) == "Action"
    assert filter_text(None, "MOVIE") == "Movie"
    assert filter_text("Action", "OVA") == "Action · OVA"


def test_empty_message_names_the_filters():
    assert "**Action · Movie**" in empty_message("Action", "MOVIE")
    assert "for **" not in empty_message(None, None)


def test_heading_names_the_order_the_filters_and_the_page():
    view = make_view(10, genre="Action", fmt="MOVIE")
    view.lists.update({"POPULARITY": shows(10), "TRENDING": shows(10)})
    heading = view.content().splitlines()[0]
    assert heading == "🏆 **Top 10 by score** · Action · Movie · page 1/2"
    assert "at least 5,000 fans" in view.content()
    view.sort = "POPULARITY"
    assert "by popularity" in view.content().splitlines()[0]
    view.sort = "TRENDING"
    assert view.content().splitlines()[0].startswith("🔥 **Top 10 trending**")
    assert "right now" in view.content()
    assert "page" not in make_view(4).content().splitlines()[0]


async def test_view_pages_and_ranks_keep_going():
    view = make_view(10)
    assert view.pages == 2 and len(view.embeds()) == CARDS_PER_PAGE
    assert view.previous_page.disabled and not view.next_page.disabled
    click = make_interaction()
    await view.next_page.callback(click)
    sent = click.response.edit_message.call_args.kwargs
    assert sent["embeds"][0].title == "Show 6" and "**#6**" in sent["embeds"][0].description
    assert view.next_page.disabled and view.indicator.label == "2 / 2"
    await view.next_page.callback(click)  # already last: stays
    assert view.page == 1
    await view.previous_page.callback(click)
    assert view.page == 0


async def test_only_the_person_who_asked_can_use_the_buttons():
    view = make_view()
    stranger = make_interaction(user_id=7)
    assert await view.interaction_check(stranger) is False
    assert "/top" in stranger.response.send_message.call_args.args[0]
    assert stranger.response.send_message.call_args.kwargs["ephemeral"] is True
    assert await view.interaction_check(make_interaction(user_id=42)) is True


async def test_sort_button_asks_for_each_order_once_and_keeps_the_filters():
    calls = []

    class FakeAniList:
        async def top(self, sort, *, genre=None, format=None):
            calls.append((sort, genre, format))
            return [show(i, popularity=1000 - i) for i in range(1, 4)]

    view = TopView(FakeAniList(), 42, shows(10), genre="Action", fmt="OVA")
    assert view.sort_button.label == "Sort: Score"
    click = make_interaction()
    await view.sort_button.callback(click)
    assert calls == [("POPULARITY", "Action", "OVA")]
    edited = click.edit_original_response.call_args.kwargs
    assert len(edited["embeds"]) == 3 and "by popularity" in edited["content"]
    assert view.sort_button.label == "Sort: Popularity" and view.page == 0
    await view.sort_button.callback(click)  # trending
    await view.sort_button.callback(click)  # back to score: remembered, no new request
    assert [c[0] for c in calls] == ["POPULARITY", "TRENDING"]
    assert view.sort == "SCORE" and len(view.shows) == 10
    await view.sort_button.callback(click)  # popularity again: remembered
    assert len(calls) == 2


async def test_sort_goes_back_to_page_one_and_fixes_the_page_buttons():
    class FakeAniList:
        async def top(self, sort, *, genre=None, format=None):
            return shows(2)

    view = TopView(FakeAniList(), 42, shows(10))
    await view.next_page.callback(make_interaction())
    assert view.page == 1
    await view.sort_button.callback(make_interaction())
    assert view.page == 0 and view.pages == 1
    assert view.previous_page.disabled and view.next_page.disabled
    assert view.indicator.label == "1 / 1"


async def test_a_failed_sort_keeps_the_current_ranking_and_says_why():
    class FakeAniList:
        async def top(self, sort, *, genre=None, format=None):
            raise AniListUnavailable("down")

    view = TopView(FakeAniList(), 42, shows(10))
    click = make_interaction()
    await view.sort_button.callback(click)
    assert view.sort == "SCORE" and view.busy is False
    message = click.followup.send.call_args
    assert "isn't responding" in message.args[0] and message.kwargs["ephemeral"] is True
    click.edit_original_response.assert_not_called()


async def test_a_second_press_while_loading_is_ignored():
    view = make_view(anilist=None)
    view.busy = True
    click = make_interaction()
    await view.sort_button.callback(click)
    click.response.defer.assert_awaited_once()
    click.edit_original_response.assert_not_called()
    assert view.sort == "SCORE"


async def test_timeout_disables_the_buttons():
    view = make_view()
    message = make_interaction().message
    message.edit = AsyncMock()
    view.message = message
    await view.on_timeout()
    assert all(c.disabled for c in view.children)
    message.edit.assert_awaited_once()


# ---------------------------------------------------------------- the command


def make_cog(settings, handler):
    client, session, _ = make_client(handler)
    return TopCog(make_bot(client, settings)), session


async def test_the_command_asks_for_the_top_by_score_with_the_chosen_filters(settings):
    page = {"Page": {"media": [show(i, averageScore=90 - i, popularity=9000) for i in range(1, 8)]}}
    cog, session = make_cog(settings, lambda q, v: page)
    interaction = make_interaction()
    await cog.top.callback(cog, interaction, "Action", "MOVIE")
    assert session.calls[0]["variables"]["genre"] == "Action"
    assert session.calls[0]["variables"]["format"] == "MOVIE"
    assert session.calls[0]["variables"]["sort"] == ["SCORE_DESC"]
    sent = interaction.followup.send.call_args.kwargs
    assert len(sent["embeds"]) == 5 and sent["wait"] is True
    assert "Action · Movie" in sent["content"] and "page 1/2" in sent["content"]
    assert sent["view"].owner_id == 42 and sent["view"].message is not None


async def test_nothing_found_says_so_without_buttons(settings):
    cog, _ = make_cog(settings, lambda q, v: {"Page": {"media": []}})
    interaction = make_interaction()
    await cog.top.callback(cog, interaction, "Horror", "ONA")
    text = interaction.followup.send.call_args.args[0]
    assert "couldn't find any anime" in text and "Horror · ONA" in text
    assert "view" not in interaction.followup.send.call_args.kwargs


async def test_adult_titles_never_appear(settings):
    page = {"Page": {"media": [show(1, isAdult=True), show(2)]}}
    cog, _ = make_cog(settings, lambda q, v: page)
    interaction = make_interaction()
    await cog.top.callback(cog, interaction, None, None)
    assert [e.title for e in interaction.followup.send.call_args.kwargs["embeds"]] == ["Show 2"]

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from kagari.cogs.season import (
    CARDS_PER_PAGE,
    MAX_SHOWN,
    SEASONS,
    SeasonCog,
    SeasonView,
    build_card,
    empty_message,
    page_count,
    pick_shows,
    season_of,
)
from tests.conftest import make_bot, make_client, make_interaction, make_media

TOKYO = ZoneInfo("Asia/Tokyo")


def show(id, popularity, title=None, **overrides):
    title = title or f"Show {id}"
    return make_media(
        id, popularity=popularity, title={"english": title, "romaji": title}, **overrides
    )


def page(*media):
    return {"Page": {"media": list(media)}}


def test_every_month_belongs_to_the_season_anilist_uses():
    months = {m: season_of(m) for m in range(1, 13)}
    assert [months[m] for m in (1, 2, 3)] == ["WINTER"] * 3
    assert [months[m] for m in (4, 5, 6)] == ["SPRING"] * 3
    assert [months[m] for m in (7, 8, 9)] == ["SUMMER"] * 3
    assert [months[m] for m in (10, 11, 12)] == ["FALL"] * 3
    assert set(months.values()) == set(SEASONS)


def test_pick_shows_keeps_the_most_popular_in_order():
    shows = [show(1, 10), show(2, 50), show(3, None), show(4, 40)]
    assert [s["id"] for s in pick_shows(shows, 3)] == [2, 4, 1]
    many = [show(i, i) for i in range(1, 60)]
    assert len(pick_shows(many)) == MAX_SHOWN


def test_card_shows_rank_format_episodes_status_start_date_score_and_genres():
    card = build_card(
        show(1, 1, "Frieren", status="RELEASING", startDate={"year": 2026, "month": 4, "day": 5}),
        3,
    )
    assert card.title == "Frieren"
    assert card.url == "https://anilist.co/anime/1"
    assert card.thumbnail.url == "https://img.example/cover.jpg"
    assert card.color.value == 0xE4A15D
    assert "**#3** by popularity" in card.description
    assert "📺 TV · 28 eps" in card.description
    assert "🗓️ Airing · started Apr 5, 2026" in card.description
    assert "9.1/10" in card.description
    assert "Adventure, Drama, Fantasy" in card.description


def test_card_says_starts_for_a_show_that_has_not_aired_yet():
    card = build_card(
        show(1, 1, status="NOT_YET_RELEASED", startDate={"year": 2027, "month": 1, "day": None}), 1
    )
    assert "Not yet released · starts Jan 2027" in card.description


def test_card_handles_one_episode_and_a_year_only_start():
    card = build_card(
        show(1, 1, episodes=1, startDate={"year": 2026, "month": None, "day": None}), 1
    )
    assert "TV · 1 ep\n" in card.description + "\n"
    assert "started 2026" in card.description


def test_card_copes_with_missing_data():
    card = build_card({"id": 9, "title": {"romaji": "Bare"}}, 12)
    assert card.title == "Bare"
    assert card.url is None
    assert card.thumbnail.url is None
    assert "**#12** by popularity" in card.description
    for missing in ("📺", "🗓️", "⭐"):
        assert missing not in card.description


def test_page_count():
    assert [page_count(n) for n in (0, 1, 5, 6, 25)] == [1, 1, 1, 2, 5]


def make_view(count, owner_id=42, **kwargs):
    shows = [show(i + 1, 1000 - i, title=f"Show {i}") for i in range(count)]
    defaults = dict(season="SPRING", year=2026, found=count)
    defaults.update(kwargs)
    return SeasonView(owner_id, shows, **defaults)


async def test_view_pages_through_the_cards_and_keeps_ranks_going():
    view = make_view(12)
    assert view.pages == 3
    assert len(view.embeds()) == CARDS_PER_PAGE
    assert view.previous_page.disabled and not view.next_page.disabled
    assert "page 1/3" in view.content()

    interaction = make_interaction()
    await view.next_page.callback(interaction)
    second = interaction.response.edit_message.call_args.kwargs
    assert [c.title for c in second["embeds"]][0] == "Show 5"
    assert "**#6** by popularity" in second["embeds"][0].description  # ranks continue

    await view.next_page.callback(interaction)
    assert view.next_page.disabled and view.indicator.label == "3 / 3"
    await view.next_page.callback(interaction)  # already on the last page: stays there
    assert view.page == 2
    await view.previous_page.callback(interaction)
    assert view.page == 1


async def test_only_the_person_who_asked_can_use_the_buttons():
    view = make_view(12, owner_id=42)
    stranger = make_interaction(user_id=7)
    assert await view.interaction_check(stranger) is False
    assert stranger.response.send_message.call_args.kwargs["ephemeral"] is True
    assert await view.interaction_check(make_interaction(user_id=42)) is True


def test_heading_names_the_season_and_year():
    text = make_view(3, season="FALL", year=2023, found=40).content()
    assert "🍂 **Fall 2023**" in text
    assert "top 3 by popularity" in text
    assert "movies, OVA and ONA" in text
    assert "AniList popularity among the 40 most popular shows of the season" in text


def test_heading_says_score_when_ranked_by_score():
    text = make_view(3, sort="SCORE", found=50).content()
    assert "top 3 by score" in text
    assert "AniList score among the 50 most popular shows of the season" in text


def test_pick_shows_by_score_puts_unscored_shows_last_and_breaks_ties_by_popularity():
    shows = [
        show(1, 500, averageScore=80),
        show(2, 100, averageScore=90),
        show(3, 900, averageScore=None),
        show(4, 300, averageScore=80),
        show(5, 50, averageScore=95),
    ]
    assert [s["id"] for s in pick_shows(shows, sort="SCORE")] == [5, 2, 1, 4, 3]
    assert [s["id"] for s in pick_shows(shows, 2, sort="SCORE")] == [5, 2]
    assert [s["id"] for s in pick_shows(shows)] == [
        3,
        1,
        4,
        2,
        5,
    ]  # the default


def test_card_says_which_ranking_the_number_belongs_to():
    assert "**#2** by score" in build_card(show(1, 1), 2, "SCORE").description
    assert "**#2** by popularity" in build_card(show(1, 1), 2, "POPULARITY").description
    assert "**#2** by popularity" in build_card(show(1, 1), 2, "nonsense").description


async def test_view_cards_follow_the_view_sort():
    view = make_view(6, sort="SCORE")
    assert "by score" in view.embeds()[0].description


async def test_a_full_page_of_huge_cards_stays_under_discord_limits():
    long = {"english": "Long Title " * 40, "romaji": "R"}
    shows = [show(i + 1, 100 - i, genres=["Genre" * 30] * 20, title=None) for i in range(25)]
    for s in shows:
        s["title"] = long
    view = SeasonView(1, shows, season="SUMMER", year=2026, found=50)
    embeds = view.embeds()
    assert len(embeds) <= 10
    assert sum(len(e) for e in embeds) <= 6000
    assert len(view.content()) <= 2000
    assert all(len(e.title) <= 256 for e in embeds)


async def test_timeout_disables_the_buttons():
    view = make_view(12)
    view.message = make_interaction().followup.send.return_value
    await view.on_timeout()
    assert all(child.disabled for child in view.children)
    view.message.edit.assert_awaited_once()


def make_cog(settings, handler):
    client, session, _ = make_client(handler)
    cog = SeasonCog(make_bot(client, settings))
    cog._now = lambda: datetime(2026, 11, 11, 20, 43, tzinfo=TOKYO)
    return cog, session


async def test_defaults_to_the_current_season_and_year(settings):
    seen = {}

    def handler(query, variables):
        seen.update(variables)
        return page(show(1, 100, "Frieren"))

    cog, _ = make_cog(settings, handler)
    interaction = make_interaction()
    await cog.season.callback(cog, interaction, None, None)  # 11 November 2026: fall
    assert seen == {"season": "FALL", "year": 2026}
    sent = interaction.followup.send.call_args.kwargs
    assert "Fall 2026" in sent["content"]
    assert [c.title for c in sent["embeds"]] == ["Frieren"]
    assert "view" not in sent  # one page: no buttons


async def test_a_chosen_season_and_year_are_used(settings):
    seen = {}
    cog, _ = make_cog(settings, lambda q, v: seen.update(v) or page(show(1, 1)))
    await cog.season.callback(cog, make_interaction(), "WINTER", 2019)
    assert seen == {"season": "WINTER", "year": 2019}


async def test_year_alone_means_the_current_season_of_that_year(settings):
    seen = {}
    cog, _ = make_cog(settings, lambda q, v: seen.update(v) or page(show(1, 1)))
    await cog.season.callback(cog, make_interaction(), None, 2020)
    assert seen == {"season": "FALL", "year": 2020}


async def test_season_alone_means_this_year(settings):
    seen = {}
    cog, _ = make_cog(settings, lambda q, v: seen.update(v) or page(show(1, 1)))
    await cog.season.callback(cog, make_interaction(), "SPRING", None)
    assert seen == {"season": "SPRING", "year": 2026}


async def test_the_day_is_decided_by_the_configured_timezone(settings):
    seen = {}
    cog, _ = make_cog(settings, lambda q, v: seen.update(v) or page(show(1, 1)))
    cog._now = lambda: datetime(2026, 3, 31, 23, 30, tzinfo=TOKYO)  # still March in Japan
    await cog.season.callback(cog, make_interaction(), None, None)
    assert seen["season"] == "WINTER"
    cog._now = lambda: datetime(2026, 4, 1, 0, 30, tzinfo=TOKYO)
    await cog.season.callback(cog, make_interaction(), None, None)
    assert seen["season"] == "SPRING"


async def test_an_unknown_season_value_falls_back_to_the_current_one(settings):
    seen = {}
    cog, _ = make_cog(settings, lambda q, v: seen.update(v) or page(show(1, 1)))
    await cog.season.callback(cog, make_interaction(), "MONSOON", None)
    assert seen["season"] == "FALL"


async def test_nothing_found_says_so(settings):
    cog, _ = make_cog(settings, lambda q, v: page())
    interaction = make_interaction()
    await cog.season.callback(cog, interaction, "SUMMER", 1950)
    assert interaction.followup.send.call_args.args[0] == empty_message("SUMMER", 1950)
    assert "Nothing found" in empty_message("SUMMER", 1950)


async def test_many_shows_come_with_buttons_and_only_the_top_25(settings):
    shows = [show(i + 1, i, f"Show {i}") for i in range(50)]
    cog, _ = make_cog(settings, lambda q, v: page(*shows))
    interaction = make_interaction()
    await cog.season.callback(cog, interaction, None, None)
    sent = interaction.followup.send.call_args.kwargs
    view = sent["view"]
    assert isinstance(view, SeasonView)
    assert len(view.shows) == MAX_SHOWN and view.pages == 5
    assert [c.title for c in sent["embeds"]][0] == "Show 49"  # the most popular comes first
    assert view.message is interaction.followup.send.return_value


async def test_adult_titles_are_never_shown(settings):
    cog, _ = make_cog(
        settings, lambda q, v: page(show(1, 5, "Safe"), show(2, 9, "Adult", isAdult=True))
    )
    interaction = make_interaction()
    await cog.season.callback(cog, interaction, None, None)
    assert [c.title for c in interaction.followup.send.call_args.kwargs["embeds"]] == ["Safe"]


async def test_repeating_a_season_reuses_the_cached_answer(settings):
    cog, session = make_cog(settings, lambda q, v: page(show(1, 1)))
    await cog.season.callback(cog, make_interaction(), "SPRING", 2026)
    await cog.season.callback(cog, make_interaction(), "SPRING", 2026)
    assert len(session.calls) == 1
    await cog.season.callback(cog, make_interaction(), "SUMMER", 2026)
    assert len(session.calls) == 2


@pytest.mark.parametrize("year", [1940, 2100])
def test_the_year_limits_are_accepted_by_discord(year):
    from kagari.cogs.season import MAX_YEAR, MIN_YEAR

    assert MIN_YEAR <= year <= MAX_YEAR


async def test_sort_button_switches_between_popularity_and_score(settings):
    shows = [
        show(1, 900, "Popular", averageScore=70),
        show(2, 100, "Loved", averageScore=95),
        show(3, 500, "Middle", averageScore=85),
    ]
    cog, _ = make_cog(settings, lambda q, v: page(*shows))
    interaction = make_interaction()
    await cog.season.callback(cog, interaction, None, None)
    sent = interaction.followup.send.call_args.kwargs
    assert [c.title for c in sent["embeds"]] == ["Popular", "Middle", "Loved"]
    assert "by popularity" in sent["content"]
    view = sent["view"]
    assert view.sort_button.label == "Sort: Popularity"

    click = make_interaction()
    await view.sort_button.callback(click)
    edited = click.response.edit_message.call_args.kwargs
    assert [c.title for c in edited["embeds"]] == ["Loved", "Middle", "Popular"]
    assert "by score" in edited["content"]
    assert "**#1** by score" in edited["embeds"][0].description
    assert view.sort_button.label == "Sort: Score"

    await view.sort_button.callback(click)  # and back again
    edited = click.response.edit_message.call_args.kwargs
    assert [c.title for c in edited["embeds"]] == ["Popular", "Middle", "Loved"]
    assert view.sort_button.label == "Sort: Popularity"


async def test_sort_button_starts_again_from_page_one():
    view = make_view(12)
    interaction = make_interaction()
    await view.next_page.callback(interaction)
    assert view.page == 1
    await view.sort_button.callback(interaction)
    assert view.page == 0
    assert view.previous_page.disabled
    assert "page 1/3" in interaction.response.edit_message.call_args.kwargs["content"]


async def test_sorting_never_asks_anilist_again(settings):
    cog, session = make_cog(settings, lambda q, v: page(show(1, 1), show(2, 2)))
    interaction = make_interaction()
    await cog.season.callback(cog, interaction, "SPRING", 2026)
    view = interaction.followup.send.call_args.kwargs["view"]
    await view.sort_button.callback(make_interaction())
    assert len(session.calls) == 1


async def test_only_the_person_who_asked_can_sort():
    view = make_view(12, owner_id=42)
    stranger = make_interaction(user_id=7)
    assert await view.interaction_check(stranger) is False


async def test_a_short_list_has_only_the_sort_button(settings):
    cog, _ = make_cog(settings, lambda q, v: page(show(1, 1), show(2, 2), show(3, 3)))
    interaction = make_interaction()
    await cog.season.callback(cog, interaction, None, None)
    view = interaction.followup.send.call_args.kwargs["view"]
    assert [child.label for child in view.children] == ["Sort: Popularity"]


async def test_a_single_show_comes_without_buttons(settings):
    cog, _ = make_cog(settings, lambda q, v: page(show(1, 1)))
    interaction = make_interaction()
    await cog.season.callback(cog, interaction, None, None)
    assert "view" not in interaction.followup.send.call_args.kwargs


async def test_a_long_list_has_paging_and_sort_buttons():
    view = make_view(12)
    assert [child.label for child in view.children] == [
        "Previous",
        "1 / 3",
        "Next",
        "Sort: Popularity",
    ]


def test_a_view_given_an_unknown_sort_uses_popularity():
    assert make_view(3, sort="RANDOM").sort == "POPULARITY"


def test_the_command_has_no_sort_option():
    from kagari.cogs.season import SeasonCog

    names = [p.name for p in SeasonCog.season.parameters]
    assert names == ["season", "year"]


def test_the_season_query_asks_for_movies_and_ovas_too():
    from kagari import anilist

    formats = anilist.Q_SEASON.split("format_in:")[1].split("]")[0]
    for wanted in ("TV", "TV_SHORT", "MOVIE", "OVA", "ONA"):
        assert wanted in formats
    for unwanted in ("SPECIAL", "MUSIC"):
        assert unwanted not in formats

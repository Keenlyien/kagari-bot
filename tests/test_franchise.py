import discord

from kagari import franchise as fr
from kagari.anilist import AniListUnavailable
from kagari.franchise import (
    Franchise,
    Related,
    add_franchise_fields,
    build_franchise,
    menu_description,
    order_text,
    related_text,
    season_formats,
    summary_text,
)
from tests.conftest import make_client, make_media


def node(id, *, format="TV", year=2020, title=None, type="ANIME", adult=False, episodes=12):
    return {
        "id": id,
        "type": type,
        "format": format,
        "status": "FINISHED",
        "episodes": episodes,
        "seasonYear": year,
        "isAdult": adult,
        "title": {"romaji": title or f"Show {id}", "english": None},
        "startDate": {"year": year, "month": 1, "day": 1},
    }


def edge(relation, id, **kwargs):
    return {"relationType": relation, "node": node(id, **kwargs)}


def media(id, edges, **overrides):
    overrides.setdefault("format", "TV")
    overrides.setdefault("seasonYear", 2020 + id)
    overrides.setdefault("startDate", {"year": 2020 + id, "month": 1, "day": 1})
    overrides.setdefault("title", {"romaji": f"Show {id}", "english": None})
    return make_media(id, relations={"edges": edges}, **overrides)


def season_chain(length):
    """Seasons 1..length, each linked to its neighbours. Returns (graph, info)."""
    graph = {}
    for i in range(1, length + 1):
        edges = []
        if i > 1:
            edges.append(edge("PREQUEL", i - 1, year=2020 + i - 1))
        if i < length:
            edges.append(edge("SEQUEL", i + 1, year=2020 + i + 1))
        graph[i] = edges
    return graph


def batch_handler(graph):
    def handler(query, variables):
        assert "id_in" in query, "only the series walk should reach this handler"
        return {
            "Page": {
                "media": [{"id": i, "relations": {"edges": graph[i]}} for i in variables["ids"]]
            }
        }

    return handler


async def franchise_of(graph, start, **overrides):
    client, session, _ = make_client(batch_handler(graph))
    result = await build_franchise(client, media(start, graph[start], **overrides))
    return result, session


# ---------------------------------------------------------------- building


async def test_a_standalone_show_costs_no_extra_requests():
    client, session, _ = make_client(batch_handler({}))
    result = await build_franchise(client, make_media(1))
    assert session.calls == []
    assert result.seasons == 1 and result.complete
    assert result.menu == [] and result.hidden == 0
    assert summary_text(result) == "1 season · no related anime found"


async def test_walks_both_directions_and_counts_every_season():
    result, session = await franchise_of(season_chain(6), start=3)
    assert result.seasons == 6
    assert result.complete
    assert [m.id for m in result.members] == [1, 2, 3, 4, 5, 6]  # release order
    assert len(session.calls) == 3
    assert summary_text(result) == "6 seasons"
    assert [m.id for m in result.menu] == [1, 2, 4, 5, 6]  # everything but the current show


async def test_each_walk_step_asks_about_many_shows_in_one_request():
    _, session = await franchise_of(season_chain(6), start=3)
    assert session.calls[0]["variables"] == {"ids": [2, 4]}


async def test_a_very_long_series_is_reported_as_at_least():
    result, session = await franchise_of(season_chain(15), start=1)
    assert len(session.calls) == fr.MAX_WALK_REQUESTS
    assert not result.complete
    assert result.seasons == 1 + 1 + fr.MAX_WALK_REQUESTS
    assert "6+ seasons" in summary_text(result)
    assert "longer than I could look up" in summary_text(result)


async def test_walk_ends_quietly_when_anilist_fails_midway():
    def handler(query, variables):
        return AniListUnavailable("down")

    client, _, _ = make_client(handler)
    graph = season_chain(5)
    result = await build_franchise(client, media(2, graph[2]))
    assert not result.complete
    assert [m.id for m in result.members] == [1, 2, 3]  # the direct neighbours are still known
    assert result.seasons == 3


async def test_manga_adult_empty_and_self_relations_are_ignored():
    edges = [
        edge("ADAPTATION", 50, type="MANGA", format="MANGA"),
        edge("SEQUEL", 51, adult=True),
        {"relationType": "SEQUEL", "node": None},
        None,
        {"relationType": "SEQUEL", "node": {"id": "oops"}},
        edge("OTHER", 1),  # itself
        edge("SPIN_OFF", 52),
    ]
    graph = {1: edges}
    result, session = await franchise_of(graph, start=1)
    assert [r.id for r in result.menu] == [52]
    assert session.calls == []


async def test_the_same_show_listed_twice_appears_once():
    graph = {1: [edge("SPIN_OFF", 7), edge("SPIN_OFF", 7), edge("OTHER", 7)]}
    result, _ = await franchise_of(graph, start=1)
    assert [r.id for r in result.menu] == [7]
    assert result.menu[0].relation == "SPIN_OFF"


async def test_spin_offs_movies_and_other_related_are_counted_separately():
    edges = [
        edge("SPIN_OFF", 10),
        edge("SIDE_STORY", 11, format="OVA"),
        edge("SEQUEL", 12, format="MOVIE"),
        edge("SUMMARY", 13, format="MOVIE"),  # a recap film is not a movie of its own
        edge("CHARACTER", 14),
        edge("ALTERNATIVE", 15, format="MOVIE"),
    ]
    graph = {1: edges, 12: []}
    result, _ = await franchise_of(graph, start=1)
    assert result.spin_offs == 2
    assert result.movies == 2  # the sequel movie and the alternative-version movie
    assert result.seasons == 1
    text = summary_text(result)
    assert "1 season" in text and "2 movies" in text and "2 spin-offs / side stories" in text
    assert "3 other related" in text  # recap film, shared characters, alternative version


async def test_the_menu_lists_the_series_first_then_other_kinds_in_a_fixed_order():
    edges = [
        edge("OTHER", 40),
        edge("SPIN_OFF", 41),
        edge("SEQUEL", 2, year=2022),
        edge("PARENT", 42),
        edge("ALTERNATIVE", 43),
    ]
    graph = {1: edges, 2: []}
    result, _ = await franchise_of(graph, start=1)
    assert [r.id for r in result.menu] == [2, 42, 41, 43, 40]


async def test_the_menu_holds_25_and_counts_the_rest():
    graph = {1: [edge("OTHER", 100 + i) for i in range(30)]}
    result, _ = await franchise_of(graph, start=1)
    assert len(result.menu) == 25
    assert result.hidden == 5
    assert "5 more are not in the menu" in related_text(result)


def test_what_counts_as_a_season():
    assert season_formats("TV") == ("TV", "ONA")
    assert season_formats("MOVIE") == ("TV", "ONA")  # a film that belongs to a TV series
    assert season_formats("TV_SHORT") == ("TV_SHORT",)


async def test_a_movie_reports_the_seasons_of_its_series():
    graph = {5: [edge("PREQUEL", 4, year=2024)], 4: []}
    result, _ = await franchise_of(graph, start=5, format="MOVIE")
    assert result.seasons == 1  # the TV show before it
    assert result.movies == 1  # the movie itself


# ---------------------------------------------------------------- showing it


def related(id, title="Show", relation="SEQUEL", **kwargs):
    return Related(id=id, title=title, relation=relation, **kwargs)


def long_series(count, current):
    members = [
        related(i, f"Season {i}", year=2000 + i, format="TV", episodes=12) for i in range(count)
    ]
    return Franchise(members=members, current_id=current, seasons=count)


def test_series_order_marks_the_current_show_and_shows_a_window_of_it():
    text = order_text(long_series(20, current=10))
    lines = text.split("\n")
    assert len(lines) == fr.ORDER_LINES + 2
    assert lines[0] == "… 7 earlier"
    assert lines[-1] == "… 5 more"
    assert lines[1].startswith("8. Season 7")
    assert any(line.startswith("11. ▶ **Season 10**") for line in lines)
    assert "(2010 · TV · 12 eps)" in text


def test_the_window_sticks_to_the_end_when_the_current_show_is_last():
    lines = order_text(long_series(20, current=19)).split("\n")
    assert lines[0] == "… 12 earlier"
    assert lines[-1].startswith("20. ▶ **Season 19**")


def test_a_short_series_shows_everything_without_ellipses():
    text = order_text(long_series(3, current=0))
    assert "…" not in text
    assert text.splitlines()[0].startswith("1. ▶ **Season 0**")


def test_related_text_groups_by_kind_and_caps_the_names():
    others = [related(i, f"Spin {i}", "SPIN_OFF") for i in range(6)] + [related(99, "Odd", "OTHER")]
    text = related_text(Franchise(others=others))
    assert "**Spin-off:** Spin 0, Spin 1, Spin 2, Spin 3 +2" in text
    assert "**Other:** Odd" in text


def test_menu_description():
    item = related(1, relation="SPIN_OFF", format="OVA", year=2021, episodes=3)
    assert menu_description(item) == "Spin-off · OVA · 2021 · 3 eps"
    assert menu_description(related(2, relation="ODD_KIND")) == "Odd kind"


async def test_embed_gets_series_fields_and_a_hint_about_the_menu():
    graph = season_chain(3)
    result, _ = await franchise_of(graph, start=2)
    embed = discord.Embed(title="x")
    embed.set_footer(text="Data from AniList")
    add_franchise_fields(embed, result)
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Series"] == "3 seasons"
    assert "2. ▶ **Show 2**" in fields["Series order"]
    assert "menu below" in embed.footer.text
    assert "Related" not in fields  # everything related is already in the series order


async def test_embed_never_exceeds_discords_limits_with_enormous_titles():
    edges = [edge("SPIN_OFF", 100 + i, title="T" * 400) for i in range(25)]
    graph = {1: edges}
    result, _ = await franchise_of(graph, start=1)
    embed = discord.Embed(title="x" * 256, description="d" * 4000)
    add_franchise_fields(embed, result)
    assert len(embed) <= 6000
    assert all(len(f.value) <= 1024 for f in embed.fields)


def test_a_single_episode_is_not_pluralised():
    assert menu_description(
        related(1, relation="SEQUEL", format="MOVIE", episodes=1, year=2020)
    ) == ("Sequel · Movie · 2020 · 1 ep")

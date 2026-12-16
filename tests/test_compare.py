import discord
import pytest

from kagari.anilist import AniListUnavailable
from kagari.cogs.compare import (
    GALLERY_URL,
    WINNER,
    CompareCog,
    better,
    build_compare_embeds,
    compare_lines,
)
from tests.conftest import FakeResponse, make_bot, make_client, make_interaction, make_media


def show(id, title, **overrides):
    return make_media(id, title={"english": title, "romaji": title, "native": None}, **overrides)


@pytest.mark.parametrize(
    ("mine", "other", "expected"),
    [
        (9, 8, True),
        (8, 9, False),
        (8, 8, False),  # a tie: nobody wins
        (None, 5, False),  # no data is not a win
        (5, None, False),
        (None, None, False),
        (0, 0, False),
        (5, 0, False),  # 0 means no data for AniList scores
    ],
)
def test_better_needs_two_real_numbers_and_a_difference(mine, other, expected):
    assert better(mine, other) is expected


def test_a_column_shows_the_facts_and_marks_what_is_higher():
    high = show(1, "High", averageScore=91, popularity=5000)
    low = show(2, "Low", averageScore=70, popularity=900)
    lines = compare_lines(high, low)
    assert lines[0] == f"⭐ Score: **9.1**/10 {WINNER}"
    assert lines[1] == f"👥 Popularity: **5,000** users {WINNER}"
    assert "📺 TV · 28 eps" in lines
    assert "🗓️ Finished · 2023" in lines
    assert "🎬 Madhouse" in lines
    assert "🏷️ Adventure, Drama, Fantasy" in lines
    assert lines[-1] == "🔗 [AniList](https://anilist.co/anime/1)"

    other = "\n".join(compare_lines(low, high))
    assert "⭐ Score: **7.0**/10" in other and WINNER not in other


def test_ties_and_missing_values_get_no_marker():
    a = show(1, "A", averageScore=80, popularity=100)
    b = show(2, "B", averageScore=80, popularity=100)
    assert WINNER not in "\n".join(compare_lines(a, b))
    unscored = show(3, "C", averageScore=None, popularity=None)
    text = "\n".join(compare_lines(unscored, a))
    assert "⭐ Score: N/A" in text and "👥 Popularity: N/A" in text and WINNER not in text
    assert WINNER not in "\n".join(compare_lines(a, unscored))


def test_the_score_and_popularity_markers_are_independent():
    a = show(1, "A", averageScore=90, popularity=100)
    b = show(2, "B", averageScore=80, popularity=500)
    first, second = "\n".join(compare_lines(a, b)), "\n".join(compare_lines(b, a))
    assert f"9.0**/10 {WINNER}" in first and f"users {WINNER}" not in first
    assert f"users {WINNER}" in second and f"/10 {WINNER}" not in second


def test_missing_details_are_left_out_or_marked_unknown():
    bare = {"id": 5, "title": {"romaji": "Bare"}}
    text = "\n".join(compare_lines(bare, show(1, "Other")))
    assert "📺 Unknown format · ? eps" in text
    for icon in ("🗓️", "🎬", "🏷️", "🔗"):
        assert icon not in text


def test_a_movie_that_is_not_out_yet_and_a_studio_list_with_gaps():
    movie = show(
        6,
        "Movie",
        format="MOVIE",
        episodes=1,
        status="NOT_YET_RELEASED",
        seasonYear=None,
        startDate={"year": 2027},
        studios={"nodes": [None, {"name": "A"}, {"name": "B"}, {"name": "Cee"}]},
    )
    lines = compare_lines(movie, show(1, "Other"))
    assert "📺 Movie · 1 ep" in lines
    assert "🗓️ Not yet released · 2027" in lines
    assert "🎬 A, B" in lines  # two studios at most


def test_only_four_genres_and_markdown_is_escaped():
    media = show(
        1,
        "A",
        genres=["Action", "Comedy", "Drama", "Fantasy", "Horror"],
        studios={"nodes": [{"name": "Studio *Star*"}]},
    )
    text = "\n".join(compare_lines(media, show(2, "B")))
    assert "Action, Comedy, Drama, Fantasy" in text and "Horror" not in text
    assert "Studio \\*Star*" in text  # the opening asterisk is escaped, which is enough


def test_the_two_shows_sit_in_two_inline_columns_of_one_card():
    high = show(1, "High", averageScore=91, popularity=5000)
    low = show(2, "Low", averageScore=70, popularity=900)
    embeds = build_compare_embeds(high, low)
    main = embeds[0]
    assert main.title == "⚖️ High vs Low" and main.url == GALLERY_URL
    assert [f.name for f in main.fields] == ["High", "Low"]
    assert all(f.inline for f in main.fields)
    assert WINNER in main.fields[0].value and WINNER not in main.fields[1].value
    assert WINNER in main.footer.text and "AniList" in main.footer.text


def test_both_covers_form_a_picture_strip_made_of_two_embeds_sharing_one_link():
    one = show(1, "A", coverImage={"large": "https://img.example/a.jpg", "color": "#112233"})
    two = show(2, "B", coverImage={"large": "https://img.example/b.jpg", "color": "#445566"})
    main, extra = build_compare_embeds(one, two)
    assert main.image.url == "https://img.example/a.jpg"
    assert extra.image.url == "https://img.example/b.jpg"
    assert extra.url == main.url == GALLERY_URL
    assert extra.title is None and not extra.fields and extra.description is None


def test_with_one_cover_or_none_there_is_no_strip():
    cover = {"large": "https://img.example/a.jpg", "color": None}
    no_cover = show(2, "B", coverImage=None)
    only_second = build_compare_embeds(no_cover, show(1, "A", coverImage=cover))
    assert len(only_second) == 1 and only_second[0].image.url == cover["large"]
    assert len(build_compare_embeds(show(1, "A", coverImage=cover), no_cover)) == 1
    none = build_compare_embeds(no_cover, show(3, "C", coverImage={}))
    assert len(none) == 1 and none[0].image.url is None


def test_the_title_and_columns_cope_with_markdown_and_huge_names():
    main = build_compare_embeds(show(1, "A*B"), show(2, "C"))[0]
    assert main.title == "⚖️ A\\*B vs C"
    assert main.fields[0].name == "A*B"  # a lone asterisk cannot start formatting
    paired = build_compare_embeds(show(1, "A*B*C"), show(2, "D"))[0]
    assert paired.fields[0].name == "A\\*B*C"
    big = build_compare_embeds(show(1, "x" * 500), show(2, "y" * 500))[0]
    assert len(big.title) <= 256 and all(len(f.name) <= 256 for f in big.fields)
    assert len(big) <= 6000
    assert all(len(f.value) <= 1024 for f in big.fields)


# ---------------------------------------------------------------- the command


def make_cog(settings, shows):
    """A cog whose AniList knows `shows` ({id: media}); anything else is not found."""

    def handler(query, variables):
        if "search" in variables:
            for media in shows.values():
                if variables["search"].casefold() in media["title"]["english"].casefold():
                    return {"Media": media}
        elif variables.get("id") in shows:
            return {"Media": shows[variables["id"]]}
        return FakeResponse(404, {"errors": [{"status": 404, "message": "Not Found"}]})

    client, session, _ = make_client(handler)
    return CompareCog(make_bot(client, settings)), session


async def run(cog, first, second, user_id=42):
    interaction = make_interaction(user_id)
    await cog.compare.callback(cog, interaction, first, second)
    return interaction


async def test_two_titles_come_back_as_one_card_with_two_columns(settings):
    cog, session = make_cog(
        settings, {1: show(1, "Alpha", averageScore=90), 2: show(2, "Beta", averageScore=70)}
    )
    interaction = await run(cog, "alpha", "beta")
    interaction.response.defer.assert_awaited_once()
    sent = interaction.followup.send.call_args.kwargs
    assert "content" not in sent
    main = sent["embeds"][0]
    assert main.title == "⚖️ Alpha vs Beta"
    assert [f.name for f in main.fields] == ["Alpha", "Beta"]
    assert WINNER in main.fields[0].value
    assert sent["allowed_mentions"].everyone is False
    assert len(session.calls) == 2


async def test_autocomplete_values_work_as_titles(settings):
    cog, _ = make_cog(settings, {1: show(1, "Alpha"), 2: show(2, "Beta")})
    sent = (await run(cog, "id:2", "id:1")).followup.send.call_args.kwargs
    assert [f.name for f in sent["embeds"][0].fields] == ["Beta", "Alpha"]


async def test_blank_titles_are_refused_privately(settings):
    cog, session = make_cog(settings, {})
    for first, second in (("  ", "x"), ("x", ""), (" ", " ")):
        interaction = await run(cog, first, second)
        assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
        interaction.response.defer.assert_not_awaited()
    assert session.calls == []


async def test_the_same_anime_twice_is_explained(settings):
    cog, _ = make_cog(settings, {1: show(1, "Alpha")})
    interaction = await run(cog, "alpha", "id:1")
    assert "same anime" in interaction.followup.send.call_args.args[0]
    assert "embeds" not in interaction.followup.send.call_args.kwargs


async def test_a_title_that_is_not_found_is_named_and_defused(settings):
    cog, _ = make_cog(settings, {1: show(1, "Alpha")})
    interaction = await run(cog, "alpha", "@everyone *nothing*")
    text = interaction.followup.send.call_args.args[0]
    assert "couldn't find" in text and "\\*nothing\\*" in text
    assert "**alpha**" not in text  # the one that worked is not blamed
    assert "@​everyone" in text
    assert interaction.followup.send.call_args.kwargs["allowed_mentions"].everyone is False


async def test_two_titles_that_are_not_found_are_both_named(settings):
    cog, _ = make_cog(settings, {})
    text = (await run(cog, "nope one", "nope two")).followup.send.call_args.args[0]
    assert "**nope one** and **nope two**" in text


async def test_an_anilist_failure_reaches_the_bots_error_handler(settings):
    client, _, _ = make_client(lambda q, v: FakeResponse(503, {}))
    cog = CompareCog(make_bot(client, settings))
    with pytest.raises(AniListUnavailable):
        await run(cog, "a", "b")


# ---------------------------------------------------------------- suggestions


class FakeLookup:
    def __init__(self):
        self.asked = []

    async def suggest(self, current):
        self.asked.append(current)
        return ["suggested"]


async def test_both_boxes_use_the_title_suggester_of_anime(settings):
    cog, _ = make_cog(settings, {})
    lookup = FakeLookup()
    cog.bot.get_cog = lambda name: lookup if name == "LookupCog" else None
    assert await cog.first_autocomplete(make_interaction(), "fri") == ["suggested"]
    assert await cog.second_autocomplete(make_interaction(), "sou") == ["suggested"]
    assert lookup.asked == ["fri", "sou"]


async def test_without_the_suggester_the_typed_text_is_offered_as_a_search(settings):
    cog, _ = make_cog(settings, {})
    choices = await cog.first_autocomplete(make_interaction(), "  frieren ")
    assert [c.value for c in choices] == ["frieren"]
    assert await cog.second_autocomplete(make_interaction(), "   ") == []


def test_the_command_describes_both_boxes():
    assert isinstance(CompareCog.compare, discord.app_commands.Command)
    params = {p.name: p for p in CompareCog.compare.parameters}
    assert list(params) == ["first", "second"]
    assert all(1 <= len(p.description) <= 100 for p in params.values())

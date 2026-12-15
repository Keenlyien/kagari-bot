from kagari.embeds import DEFAULT_COLOR, build_media_embed, display_title, parse_color
from tests.conftest import make_media


def fields(embed):
    return {f.name: f.value for f in embed.fields}


def test_full_media_embed():
    embed = build_media_embed(
        make_media(nextAiringEpisode={"airingAt": 1_800_000_000, "episode": 5})
    )
    f = fields(embed)
    assert embed.title == "Frieren: Beyond Journey's End"
    assert embed.url == "https://anilist.co/anime/1"
    assert embed.color.value == 0xE4A15D
    assert embed.thumbnail.url == "https://img.example/cover.jpg"
    assert f["Format"] == "TV"
    assert f["Episodes"] == "28 · 24 min"
    assert f["Status"] == "Finished"
    assert f["Score"] == "9.1/10"
    assert f["Season"] == "Fall 2023"
    assert f["Studio"] == "Madhouse"
    assert f["Next episode"] == "Ep 5 · <t:1800000000:R>"
    assert f["Genres"] == "Adventure, Drama, Fantasy"
    assert embed.footer.text == "Data from AniList"


def test_description_is_cleaned_and_spoilers_are_removed():
    embed = build_media_embed(make_media())
    assert "spoiler" not in embed.description.lower()
    assert "<br>" not in embed.description
    assert "outlives her friends" in embed.description
    assert "Sousou no Frieren" in embed.description  # alternative titles are shown


def test_sparse_media_does_not_crash_and_has_no_empty_fields():
    embed = build_media_embed({"id": 5, "title": {"romaji": "Only Romaji"}})
    assert embed.title == "Only Romaji"
    assert embed.description == "No synopsis available."
    assert embed.color.value == DEFAULT_COLOR
    assert all(f.value for f in embed.fields)
    assert fields(embed)["Score"] == "N/A"
    assert fields(embed)["Episodes"] == "?"


def test_missing_title_entirely():
    assert display_title(None) == "Unknown title"
    assert build_media_embed({"id": 1}).title == "Unknown title"


def test_discord_size_limits_hold_for_huge_input():
    media = make_media(
        title={"english": "T" * 600, "romaji": "R" * 600, "native": "N" * 600},
        description="word " * 5000,
        genres=["Genre" * 20] * 30,
        studios={"nodes": [{"name": "S" * 300}] * 10},
    )
    embed = build_media_embed(media, header="H" * 500, footer="F" * 500)
    assert len(embed.title) <= 256
    assert len(embed.description) <= 4096
    assert len(embed) <= 6000
    assert all(len(f.value) <= 1024 for f in embed.fields)


def test_header_and_footer_overrides():
    embed = build_media_embed(
        make_media(), header="🎲 Random pick", footer="Data from AniList · Comedy"
    )
    assert embed.author.name == "🎲 Random pick"
    assert embed.footer.text == "Data from AniList · Comedy"


def test_parse_color():
    assert parse_color("#ff0000") == 0xFF0000
    assert parse_color("00ff00") == 0x00FF00
    assert parse_color("red") == DEFAULT_COLOR
    assert parse_color(None) == DEFAULT_COLOR


def test_unknown_enum_values_fall_back_to_readable_text():
    f = fields(build_media_embed(make_media(format="WEB_NOVEL", status="SOME_NEW_STATUS")))
    assert f["Format"] == "Web Novel"
    assert f["Status"] == "Some New Status"

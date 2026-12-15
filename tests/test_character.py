import discord
import pytest

from kagari.anilist import AniListUnavailable
from kagari.cogs.character import (
    MAX_MENU_OPTIONS,
    CharacterCog,
    CharacterView,
    MatchSelect,
    VoiceButton,
    VoicedSelect,
    build_character_embed,
    build_roles,
    clean_bio,
    first_show,
    lead_actor,
    not_found_message,
    rank_matches,
    voiced_options,
)
from tests.conftest import make_bot, make_client, make_interaction

# ---------------------------------------------------------------- sample data


def found(id, full, favourites=0, show="Re:Zero", year=2016, adult=False, **name):
    """One search result."""
    return {
        "id": id,
        "name": {"full": full, "native": name.get("native"), "alternative": name.get("alt", [])},
        "favourites": favourites,
        "media": {
            "nodes": [
                {"id": id * 10, "title": {"romaji": show}, "seasonYear": year, "isAdult": adult}
            ]
        },
    }


_actor_ids = {}


def actor_id(name):
    """A stable fake AniList id for each actor name."""
    return _actor_ids.setdefault(name, 9000 + len(_actor_ids))


def actors(people):
    """Voice actors as AniList sends them: a name, or a (name, id) pair (id None: none sent)."""
    result = []
    for person in people:
        name, id = person if isinstance(person, tuple) else (person, actor_id(person))
        result.append({"name": {"full": name}} | ({"id": id} if id is not None else {}))
    return result


def edge(media_id, title, role="MAIN", japanese=(), english=(), year=2016, fmt="TV", adult=False):

    return {
        "characterRole": role,
        "node": {
            "id": media_id,
            "title": {"romaji": title, "english": None},
            "format": fmt,
            "seasonYear": year,
            "isAdult": adult,
        },
        "japanese": actors(japanese),
        "english": actors(english),
    }


def detail(id=1, name="Rem", edges=None, description="A maid.", favourites=12345, **extra):
    character = {
        "id": id,
        "siteUrl": f"https://anilist.co/character/{id}",
        "name": {"full": name, "native": "レム"},
        "image": {"large": f"https://img.example/{id}.jpg"},
        "description": description,
        "favourites": favourites,
        "media": {
            "edges": edges
            if edges is not None
            else [
                edge(10, "Re:Zero", japanese=["Inori Minase"], english=["Rachel Robinson"]),
                edge(20, "Re:Zero Season 2", "SUPPORTING", ["Inori Minase"], year=2020),
                edge(30, "Re:Zero Movie", "BACKGROUND", year=2019, fmt="MOVIE"),
            ]
        },
    }
    character.update(extra)
    return character


def voiced(id, name, show="Konosuba", year=2016, role="MAIN", adult=False):
    """One character of a voice actor, as `Staff.characters` returns it."""
    media = [{"id": id * 10, "title": {"romaji": show}, "seasonYear": year, "isAdult": adult}]
    return {"role": role, "node": {"id": id, "name": {"full": name}}, "media": media}


def staff_answer(*edges):
    return {"Staff": {"id": 1, "characters": {"edges": list(edges)}}}


def make_handler(matches, details, staff=None):
    """Answers searches with `matches`, character lookups from `details` (by character id) and
    voice actor lookups from `staff` (by actor id; an actor not listed has no other roles)."""

    def handler(query, variables):
        if "Staff(" in query:
            return (staff or {}).get(variables["id"], staff_answer())
        if "characters(" in query:
            return {"Page": {"characters": matches}}
        return {"Character": details.get(variables["id"])}

    return handler


def make_cog(settings, matches, details, staff=None):
    client, session, _ = make_client(make_handler(matches, details, staff))
    return CharacterCog(make_bot(client, settings)), session


async def run(cog, name="Rem", interaction=None):
    interaction = interaction or make_interaction()
    await cog.character.callback(cog, interaction, name)
    return interaction


def options_of(select):
    return [(o.label, o.value) for o in select.options]


# ---------------------------------------------------------------- finding the right character


def test_an_exact_name_beats_a_more_popular_partial_match():
    matches = [
        found(1, "Rem Galleu", favourites=50000),
        found(2, "Rem", favourites=100),
        found(3, "Remilia", favourites=90000),
    ]
    assert [c["id"] for c in rank_matches("rem", matches)] == [2, 1, 3]


def test_among_characters_with_the_same_name_the_most_favourited_comes_first():
    matches = [found(1, "Rem", 10), found(2, "Rem", 900), found(3, "Rem", 50)]
    assert [c["id"] for c in rank_matches("Rem", matches)] == [2, 3, 1]


def test_whole_word_matches_beat_looser_ones_and_the_word_order_does_not_matter():
    matches = [
        found(1, "Lelouch's Mother", 9000),
        found(2, "Lamperouge Lelouch", 10),
        found(3, "Lelouch Lamperouge", 5),
    ]
    assert [c["id"] for c in rank_matches("Lelouch Lamperouge", matches)] == [3, 2, 1]


def test_alternative_and_native_names_count_as_names():
    by_alias = found(1, "Alpha", 1, alt=["Bee"])
    by_native = found(2, "Beta", 1, native="ベータ")
    other = found(3, "Gamma", 99)
    assert [c["id"] for c in rank_matches("bee", [other, by_alias])] == [1, 3]
    assert [c["id"] for c in rank_matches("ベータ", [other, by_native])] == [2, 3]


def test_matching_ignores_case_accents_and_punctuation():
    matches = [found(1, "Other", 99), found(2, "Léon S. Kennedy", 1)]
    assert rank_matches("LEON s kennedy", matches)[0]["id"] == 2


def test_ties_keep_anilists_order_and_repeats_are_dropped():
    matches = [found(1, "Rem", 5), found(2, "Rem", 5), found(1, "Rem", 5)]
    assert [c["id"] for c in rank_matches("Rem", matches)] == [1, 2]


def test_at_most_25_matches_are_kept():
    many = [found(i, f"Rem {i}", i) for i in range(1, 40)]
    assert len(rank_matches("rem", many)) == MAX_MENU_OPTIONS


def test_first_show_reads_the_most_popular_anime_of_a_result():
    assert first_show(found(1, "Rem", show="Re:Zero")) == "Re:Zero"
    assert first_show({"id": 1, "media": {"nodes": []}}) is None
    assert first_show({"id": 1}) is None


# ---------------------------------------------------------------- roles


def test_roles_come_in_anilists_order_each_show_once_without_adult_ones():
    character = detail(
        edges=[
            edge(10, "A"),
            edge(10, "A again"),
            edge(20, "Adult", adult=True),
            None,
            {"node": {"id": "x"}},
            edge(30, "B", "SUPPORTING"),
        ]
    )
    roles = build_roles(character)
    assert [(r.media_id, r.title, r.role) for r in roles] == [
        (10, "A", "MAIN"),
        (30, "B", "SUPPORTING"),
    ]


def test_voice_actors_are_split_by_language_and_cleaned():
    character = detail(
        edges=[edge(10, "A", japanese=["X", "X", " ", "Y"], english=["Z"]), edge(20, "B")]
    )
    first, second = build_roles(character)
    assert [a.name for a in first.japanese] == ["X", "Y"]
    assert [a.name for a in first.english] == ["Z"]
    assert second.japanese == () and second.english == ()
    broken = {"media": {"edges": [{"node": {"id": 1}, "japanese": "nope", "english": [None, {}]}]}}
    assert build_roles(broken)[0].japanese == () and build_roles(broken)[0].english == ()


def test_voice_actors_keep_their_ids_and_tolerate_a_missing_one():
    character = detail(edges=[edge(10, "A", japanese=["X", ("Nameless", None)], english=["Z"])])
    role = build_roles(character)[0]
    assert [(a.id, a.name) for a in role.japanese] == [(actor_id("X"), "X"), (None, "Nameless")]
    assert role.actors("JAPANESE") == role.japanese and role.actors("ENGLISH") == role.english
    junk = {
        "media": {"edges": [{"node": {"id": 1}, "japanese": [{"id": "x", "name": {"full": "Q"}}]}]}
    }
    assert build_roles(junk)[0].japanese[0].id is None


def test_the_lead_actor_is_the_first_one_that_can_be_looked_up():
    character = detail(edges=[edge(10, "A", japanese=[("Nameless", None), "Second", "Third"])])
    role = build_roles(character)[0]
    assert lead_actor(role, "JAPANESE").name == "Second"
    assert lead_actor(role, "ENGLISH") is None
    assert lead_actor(build_roles(detail(edges=[edge(10, "A")]))[0], "JAPANESE") is None


def test_voiced_options_leave_out_the_shown_character_repeats_and_broken_entries():
    edges = [
        voiced(1, "Rem"),  # the character on the card
        voiced(2, "Megumin", show="Konosuba", year=2016, role="MAIN"),
        voiced(2, "Megumin again"),
        voiced(3, "Emilia", show="Re:Zero", year=None, role="SUPPORTING"),
        {"role": "MAIN", "node": {"id": "x", "name": {"full": "Bad id"}}, "media": []},
        {"role": None, "node": {"id": 4, "name": {}}},
        {"node": None},
    ]
    options = voiced_options(edges, current_id=1)
    assert options == [
        (2, "Megumin", "Main character · Konosuba (2016)"),
        (3, "Emilia", "Supporting character · Re:Zero"),
        (4, "Unknown character", ""),
    ]


def test_voiced_options_are_cut_to_what_one_dropdown_can_hold():
    edges = [voiced(i, f"Char {i}") for i in range(1, 40)]
    assert len(voiced_options(edges, current_id=None)) == MAX_MENU_OPTIONS


# ---------------------------------------------------------------- the card


def card(character=None, index=0):
    character = character or detail()
    return build_character_embed(character, build_roles(character)[index])


def test_card_shows_name_picture_series_role_voice_actors_and_bio():
    embed = card()
    assert embed.title == "Rem"
    assert embed.url == "https://anilist.co/character/1"
    assert embed.thumbnail.url == "https://img.example/1.jpg"
    assert embed.description.startswith("*レム*")
    assert "📺 **Re:Zero** (2016) · Main character" in embed.description
    assert "🎙️ Japanese: Inori Minase" in embed.description
    assert "🎙️ English: Rachel Robinson" in embed.description
    assert embed.description.endswith("A maid.")
    assert embed.footer.text == "❤️ 12,345 favourites · Data from AniList"


def test_card_for_another_role_shows_that_shows_role_and_voice_actors():
    embed = card(index=1)
    assert "**Re:Zero Season 2** (2020) · Supporting character" in embed.description
    assert "Japanese: Inori Minase" in embed.description
    assert "English" not in embed.description  # no English voice actor in that show


def test_card_without_any_voice_actor_says_so():
    embed = card(index=2)
    assert "Background character" in embed.description
    assert "🎙️ No voice actor listed" in embed.description


def test_card_shows_two_voice_actors_per_language_and_counts_the_rest():
    character = detail(edges=[edge(10, "A", japanese=["P", "Q", "R", "S"], english=["T", "U"])])
    text = card(character).description
    assert "🎙️ Japanese: P, Q +2 more" in text
    assert "🎙️ English: T, U\n" in text + "\n"


def test_card_copes_with_missing_data():
    bare = {"id": 5, "media": {"edges": [{"node": {"id": 1, "title": {}}}]}}
    embed = card(bare)
    assert embed.title == "Unknown character"
    assert embed.url is None and embed.thumbnail.url is None
    assert "Unknown title" in embed.description and "No description available." in embed.description
    assert embed.footer.text == "Data from AniList"
    assert "(" not in embed.description.split("\n")[0].split("Unknown title")[1]  # no year


def test_card_does_not_repeat_the_native_name_when_it_is_the_name():
    character = detail(name="レム")
    assert not card(character).description.startswith("*")


def test_card_neutralises_markdown_in_names_and_titles():
    character = detail(
        name="**Bold** Name",
        edges=[edge(10, "_Under_ *Score*", japanese=["Ac*tor"])],
    )
    embed = card(character)
    assert "**Bold**" in embed.title  # titles are not formatted by Discord
    assert "**\\_Under\\_ \\*Score\\***" in embed.description
    assert "Japanese: Ac\\*tor" in embed.description


def test_bio_drops_spoilers_pictures_links_and_headings():
    raw = (
        "# Profile\n__Age:__ 17\n__Height:__ 154 cm\n\n"
        "img220(https://example.com/pic.png)\n"
        "She is [a maid](https://example.com) of the manor. ~!She dies!~ Later.\n\n\n\n"
        "Unclosed ~!spoiler"
    )
    text = clean_bio(raw)
    assert "**Age:** 17" in text and "**Height:** 154 cm" in text
    assert "__" not in text and "#" not in text
    assert "img220" not in text and "example.com" not in text
    assert "She is a maid of the manor." in text
    assert "dies" not in text and "spoiler" not in text
    assert "\n\n\n" not in text


def test_bio_is_cut_short_and_never_leaves_bold_open():
    text = clean_bio("__" + "word " * 400 + "__", limit=100)
    assert len(text) <= 100
    assert text.count("**") % 2 == 0
    assert text.endswith("…")
    assert clean_bio(None) == "" and clean_bio("   ") == ""


def test_bio_keeps_a_short_text_as_it_is():
    assert clean_bio("Short and sweet.") == "Short and sweet."


# ---------------------------------------------------------------- the command

# Rem's voice actors in the sample data (see detail()): Inori Minase (Japanese) and
# Rachel Robinson (English)
INORI = actor_id("Inori Minase")
RACHEL = actor_id("Rachel Robinson")
INORI_ROLES = staff_answer(voiced(1, "Rem"), voiced(7, "Echidna", "Re:Zero"), voiced(8, "Lilia"))
RACHEL_ROLES = staff_answer(voiced(1, "Rem"), voiced(9, "Some Dub Role", "Other"))


def rem_cog(settings, **kw):
    return make_cog(
        settings,
        kw.get("matches", [found(1, "Rem")]),
        kw.get("details", {1: detail(1)}),
        kw.get("staff", {INORI: INORI_ROLES, RACHEL: RACHEL_ROLES}),
    )


async def test_shows_the_best_match_with_matches_other_roles_and_a_voice_button(settings):
    matches = [found(2, "Rem Galleu", 5), found(1, "Rem", 1, show="Re:Zero")]
    cog, session = rem_cog(
        settings, matches=matches, details={1: detail(1), 2: detail(2, "Rem Galleu")}
    )
    interaction = await run(cog)
    sent = interaction.followup.send.call_args.kwargs
    assert sent["embed"].title == "Rem"
    view = sent["view"]
    assert (
        isinstance(view, CharacterView) and view.message is interaction.followup.send.return_value
    )
    matches_menu, voiced_menu, button = view.children
    assert isinstance(matches_menu, MatchSelect) and options_of(matches_menu) == [
        ("Rem Galleu", "2")
    ]
    assert isinstance(voiced_menu, VoicedSelect)
    # the Japanese actor's other characters, without Rem herself
    assert options_of(voiced_menu) == [("Echidna", "7"), ("Lilia", "8")]
    assert "Inori Minase" in voiced_menu.placeholder and "Japanese" in voiced_menu.placeholder
    assert isinstance(button, VoiceButton) and button.label == "Voice: Japanese"
    # one search, one character lookup, one voice actor lookup
    assert [c["variables"] for c in session.calls] == [
        {"search": "Rem"},
        {"id": 1},
        {"id": INORI},
    ]


async def test_a_character_without_voice_actors_or_matches_has_no_controls(settings):
    only = detail(1, edges=[edge(10, "Re:Zero")])
    cog, session = make_cog(settings, [found(1, "Rem")], {1: only})
    sent = (await run(cog)).followup.send.call_args.kwargs
    assert "view" not in sent and sent["embed"].title == "Rem"
    assert len(session.calls) == 2  # no voice actor, so nothing more to look up


async def test_one_match_and_both_languages_has_the_other_roles_and_the_voice_button(settings):
    cog, _ = rem_cog(settings)
    view = (await run(cog)).followup.send.call_args.kwargs["view"]
    assert [type(c) for c in view.children] == [VoicedSelect, VoiceButton]


async def test_with_only_one_voice_language_there_is_no_voice_button(settings):
    japanese_only = detail(1, edges=[edge(10, "Re:Zero", japanese=["Inori Minase"])])
    cog, _ = rem_cog(settings, details={1: japanese_only})
    view = (await run(cog)).followup.send.call_args.kwargs["view"]
    assert [type(c) for c in view.children] == [VoicedSelect]
    assert view.language == "JAPANESE"


async def test_with_only_an_english_actor_the_english_roles_are_shown(settings):
    english_only = detail(1, edges=[edge(10, "Re:Zero", english=["Rachel Robinson"])])
    cog, _ = rem_cog(settings, details={1: english_only})
    view = (await run(cog)).followup.send.call_args.kwargs["view"]
    assert view.language == "ENGLISH"
    assert [type(c) for c in view.children] == [VoicedSelect]
    assert options_of(view.children[0]) == [("Some Dub Role", "9")]


async def test_a_voice_actor_without_other_roles_has_no_dropdown_but_keeps_the_button(settings):
    cog, _ = rem_cog(settings, staff={INORI: staff_answer(voiced(1, "Rem")), RACHEL: RACHEL_ROLES})
    view = (await run(cog)).followup.send.call_args.kwargs["view"]
    assert [type(c) for c in view.children] == [VoiceButton]


async def test_an_actor_without_an_id_cannot_be_looked_up(settings):
    nameless = detail(1, edges=[edge(10, "Re:Zero", japanese=[("Inori Minase", None)])])
    cog, session = rem_cog(settings, details={1: nameless})
    sent = (await run(cog)).followup.send.call_args.kwargs
    assert "view" not in sent
    assert "Inori Minase" in sent["embed"].description  # the name still shows on the card
    assert len(session.calls) == 2


async def test_many_matches_with_no_voice_actor_has_only_the_matches_dropdown(settings):
    only = detail(1, edges=[edge(10, "Re:Zero")])
    cog, _ = make_cog(settings, [found(1, "Rem"), found(2, "Rem Two")], {1: only})
    view = (await run(cog)).followup.send.call_args.kwargs["view"]
    assert [type(c) for c in view.children] == [MatchSelect]


async def test_if_the_voice_actor_lookup_fails_the_card_still_appears(settings):
    def handler(query, variables):
        if "Staff(" in query:
            return AniListUnavailable("down")
        return make_handler([found(1, "Rem"), found(2, "Ram")], {1: detail(1)})(query, variables)

    client, _, _ = make_client(handler)
    interaction = await run(CharacterCog(make_bot(client, settings)))
    sent = interaction.followup.send.call_args.kwargs
    assert sent["embed"].title == "Rem"
    # the matches dropdown and the voice button still work; only the other roles are missing
    assert [type(c) for c in sent["view"].children] == [MatchSelect, VoiceButton]


async def test_nothing_found_says_so_without_pinging_anyone(settings):
    cog, session = make_cog(settings, [], {})
    interaction = await run(cog, "@everyone **zzzz**")
    message = interaction.followup.send.call_args.args[0]
    assert "couldn't find an anime character" in message
    assert "@everyone" not in message.replace("@​everyone", "")
    assert interaction.followup.send.call_args.kwargs["allowed_mentions"].everyone is False
    assert len(session.calls) == 1


def test_the_not_found_text_is_cut_short_for_long_input():
    assert len(not_found_message("x" * 100)) < 200


async def test_a_match_with_no_usable_roles_counts_as_not_found(settings):
    adult_only = detail(1, edges=[edge(10, "Hidden", adult=True)])
    cog, _ = make_cog(settings, [found(1, "Rem")], {1: adult_only})
    interaction = await run(cog)
    assert "couldn't find" in interaction.followup.send.call_args.args[0]


async def test_adult_only_characters_in_search_are_never_shown(settings):
    cog, _ = make_cog(settings, [found(1, "Hidden", adult=True)], {1: detail(1)})
    assert "couldn't find" in (await run(cog)).followup.send.call_args.args[0]


async def test_a_name_with_no_letters_or_digits_is_not_searched(settings):
    cog, session = make_cog(settings, [found(1, "Rem")], {1: detail(1)})
    interaction = await run(cog, "🔥🔥")
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
    interaction.response.defer.assert_not_awaited()
    assert session.calls == []


async def test_the_name_is_trimmed_before_searching(settings):
    cog, session = make_cog(settings, [found(1, "Rem")], {1: detail(1)})
    await run(cog, "  Rem  ")
    assert session.calls[0]["variables"] == {"search": "Rem"}


async def test_anilist_errors_reach_the_global_handler(settings):
    client, _, _ = make_client(lambda q, v: AniListUnavailable("down"))
    cog = CharacterCog(make_bot(client, settings))
    with pytest.raises(AniListUnavailable):
        await run(cog)


async def test_repeating_a_search_reuses_the_cached_answers(settings):
    cog, session = rem_cog(settings)
    await run(cog)
    await run(cog)
    assert len(session.calls) == 3  # search, character, voice actor: all cached the second time


# ---------------------------------------------------------------- the controls


def make_view(matches=None, character=None, owner_id=42):
    matches = matches if matches is not None else [found(1, "Rem"), found(2, "Ram")]
    client = make_client(lambda q, v: {})[0]
    return CharacterView(client, owner_id, matches, character or detail())


async def loaded_view(matches=None, details=None, staff=None, owner_id=42):
    """A view whose card is Rem, ready to use, backed by fake answers (see make_handler)."""
    matches = matches if matches is not None else [found(1, "Rem"), found(2, "Ram")]
    details = details if details is not None else {1: detail(1), 2: detail(2, "Ram")}
    staff = staff if staff is not None else {INORI: INORI_ROLES, RACHEL: RACHEL_ROLES}
    client, session, _ = make_client(make_handler(matches, details, staff))
    view = CharacterView(client, owner_id, matches, details[1])
    await view.load_voiced()
    return view, session


async def test_the_voice_button_switches_to_the_other_language_and_back():
    view, session = await loaded_view()
    assert options_of(view.children[1]) == [("Echidna", "7"), ("Lilia", "8")]

    interaction = make_interaction()
    await view.switch_voice(interaction)
    interaction.response.defer.assert_awaited_once()
    edited = interaction.edit_original_response.call_args.kwargs
    assert edited["view"] is view and edited["embed"].title == "Rem"
    assert view.language == "ENGLISH" and view.actor.name == "Rachel Robinson"
    matches_menu, voiced_menu, button = view.children
    assert options_of(voiced_menu) == [("Some Dub Role", "9")]  # the English actor's own roles
    assert "Rachel Robinson" in voiced_menu.placeholder and "English" in voiced_menu.placeholder
    assert button.label == "Voice: English"

    await view.switch_voice(interaction)  # and back again
    assert view.language == "JAPANESE"
    assert options_of(view.children[1]) == [("Echidna", "7"), ("Lilia", "8")]
    assert view.children[2].label == "Voice: Japanese"
    # one lookup for each actor; going back to the first one came from the cache
    assert [c["variables"] for c in session.calls] == [{"id": INORI}, {"id": RACHEL}]


async def test_switching_voice_uses_the_cache_when_it_was_seen_before():
    view, session = await loaded_view()
    await view.switch_voice(make_interaction())
    calls = len(session.calls)
    await view.switch_voice(make_interaction())  # Japanese again: already fetched
    assert len(session.calls) == calls


async def test_a_failed_voice_switch_tells_only_the_user_and_changes_nothing():
    view, _ = await loaded_view(staff={INORI: INORI_ROLES})  # the English actor is unknown
    client, _, _ = make_client(
        lambda q, v: AniListUnavailable("down") if v["id"] == RACHEL else INORI_ROLES
    )
    view.anilist = client
    interaction = make_interaction()
    await view.switch_voice(interaction)
    assert "isn't responding" in interaction.followup.send.call_args.args[0]
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True
    interaction.edit_original_response.assert_not_awaited()
    assert view.language == "JAPANESE" and not view.busy
    assert options_of(view.children[1]) == [("Echidna", "7"), ("Lilia", "8")]


async def test_switching_voice_with_only_one_language_does_nothing():
    only_japanese = detail(1, edges=[edge(10, "Re:Zero", japanese=["Inori Minase"])])
    view, session = await loaded_view(details={1: only_japanese})
    calls = len(session.calls)
    interaction = make_interaction()
    await view.switch_voice(interaction)
    interaction.edit_original_response.assert_not_awaited()
    assert view.language == "JAPANESE" and len(session.calls) == calls and not view.busy


async def test_a_voice_switch_while_loading_is_ignored():
    view, session = await loaded_view()
    calls = len(session.calls)
    view.busy = True
    interaction = make_interaction()
    await view.switch_voice(interaction)
    interaction.response.defer.assert_awaited_once()
    interaction.edit_original_response.assert_not_awaited()
    assert view.language == "JAPANESE" and len(session.calls) == calls


async def test_picking_another_character_of_the_voice_actor_loads_them_and_their_roles():
    megumin = detail(
        7,
        "Echidna",
        edges=[edge(40, "Re:Zero", japanese=["Inori Minase"], english=["Someone Else"])],
    )
    view, session = await loaded_view(details={1: detail(1), 7: megumin})
    interaction = make_interaction()
    await view.pick_character(interaction, 7)
    interaction.response.defer.assert_awaited_once()
    edited = interaction.edit_original_response.call_args.kwargs
    assert edited["embed"].title == "Echidna" and edited["view"] is view
    assert view.character["id"] == 7
    # her voice actor's other characters now exclude her and include Rem
    voiced_menu = next(c for c in view.children if isinstance(c, VoicedSelect))
    assert options_of(voiced_menu) == [("Rem", "1"), ("Lilia", "8")]
    assert {"id": 7} in [c["variables"] for c in session.calls]


async def test_a_newly_picked_character_keeps_the_chosen_language_when_they_have_that_voice():
    other = detail(
        2,
        "Ram",
        edges=[edge(40, "Re:Zero", japanese=["Rie Takahashi"], english=["Rachel Robinson"])],
    )
    staff = {actor_id("Rie Takahashi"): staff_answer(), RACHEL: RACHEL_ROLES, INORI: INORI_ROLES}
    view, _ = await loaded_view(details={1: detail(1), 2: other}, staff=staff)
    await view.switch_voice(make_interaction())  # English
    await view.pick_character(make_interaction(), 2)
    assert view.language == "ENGLISH" and view.actor.name == "Rachel Robinson"


async def test_a_newly_picked_character_without_that_language_falls_back_to_the_other():
    other = detail(2, "Ram", edges=[edge(40, "Re:Zero", japanese=["Rie Takahashi"])])
    staff = {
        actor_id("Rie Takahashi"): staff_answer(voiced(2, "Ram"), voiced(5, "Megumin")),
        RACHEL: RACHEL_ROLES,
    }
    view, _ = await loaded_view(details={1: detail(1), 2: other}, staff=staff)
    await view.switch_voice(make_interaction())
    assert view.language == "ENGLISH"
    await view.pick_character(make_interaction(), 2)
    assert view.language == "JAPANESE" and view.actor.name == "Rie Takahashi"
    assert options_of(next(c for c in view.children if isinstance(c, VoicedSelect))) == [
        ("Megumin", "5")
    ]
    assert not any(isinstance(c, VoiceButton) for c in view.children)  # one language only


async def test_picking_another_match_still_works():
    view, _ = await loaded_view()
    interaction = make_interaction()
    await view.pick_character(interaction, 2)
    edited = interaction.edit_original_response.call_args.kwargs
    assert edited["embed"].title == "Ram"
    assert options_of(view.children[0]) == [("Rem", "1")]  # the matches menu offers Rem again


async def test_a_failed_character_load_tells_only_the_user_and_keeps_the_card():
    client, _, _ = make_client(lambda q, v: AniListUnavailable("down"))
    view = CharacterView(client, 42, [found(1, "Rem"), found(2, "Ram")], detail())
    interaction = make_interaction()
    await view.pick_character(interaction, 2)
    assert "isn't responding" in interaction.followup.send.call_args.args[0]
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True
    interaction.edit_original_response.assert_not_awaited()
    assert view.character["id"] == 1 and not view.busy


async def test_a_character_that_cannot_be_shown_is_reported():
    client, _, _ = make_client(lambda q, v: {"Character": None})
    view = CharacterView(client, 42, [found(1, "Rem"), found(2, "Ram")], detail())
    interaction = make_interaction()
    await view.pick_character(interaction, 2)
    assert "couldn't find" in interaction.followup.send.call_args.args[0]


async def test_a_second_pick_while_loading_is_ignored():
    view = make_view()
    view.busy = True
    interaction = make_interaction()
    await view.pick_character(interaction, 2)
    interaction.response.defer.assert_awaited_once()
    interaction.edit_original_response.assert_not_awaited()


async def test_only_the_person_who_asked_can_use_the_controls():
    view = make_view(owner_id=42)
    stranger = make_interaction(user_id=7)
    assert await view.interaction_check(stranger) is False
    assert stranger.response.send_message.call_args.kwargs["ephemeral"] is True
    assert await view.interaction_check(make_interaction(user_id=42)) is True


async def test_the_controls_call_the_right_view_methods(monkeypatch):
    view, _ = await loaded_view()
    seen = []

    async def pick_character(interaction, character_id, *, via_matches):
        seen.append(("pick", character_id, via_matches))

    async def switch_voice(interaction):
        seen.append(("voice",))

    view.pick_character, view.switch_voice = pick_character, switch_voice
    matches_menu, voiced_menu, button = view.children
    monkeypatch.setattr(discord.ui.Select, "values", property(lambda self: ["77"]))
    await matches_menu.callback(make_interaction())
    await voiced_menu.callback(make_interaction())
    await button.callback(make_interaction())
    assert seen == [("pick", 77, True), ("pick", 77, False), ("voice",)]


async def test_timeout_disables_the_controls():
    view = make_view()
    view.message = make_interaction().followup.send.return_value
    await view.on_timeout()
    assert all(child.disabled for child in view.children)
    view.message.edit.assert_awaited_once()
    await make_view().on_timeout()  # never sent: nothing to edit, and no error


# ---------------------------------------------------------------- Discord's limits


async def test_huge_data_stays_inside_discords_limits():
    long = "Very Long Name " * 30
    edges = [
        edge(100 + i, long, japanese=[long] * 5, english=[long] * 5, year=2000 + i % 20)
        for i in range(25)
    ]
    character = detail(1, name=long, edges=edges, description="word " * 2000)
    matches = [found(i, long, i, show=long) for i in range(1, 26)]
    big = staff_answer(*[voiced(i + 100, long, long, 2000, "SUPPORTING") for i in range(40)])
    client = make_client(lambda q, v: big)[0]
    view = CharacterView(client, 1, matches, character)
    await view.load_voiced()

    embed = view.embed()
    assert len(embed) <= 6000
    assert len(embed.title) <= 256 and len(embed.description) <= 4096
    assert len(embed.footer.text) <= 2048

    matches_menu, voiced_menu, button = view.children
    for select in (matches_menu, voiced_menu):
        assert 1 <= len(select.options) <= 25
        assert len(select.placeholder) <= 150
        for option in select.options:
            assert 1 <= len(option.label) <= 100
            assert option.description is None or len(option.description) <= 100
    assert len(matches_menu.options) == 24  # the other 24 matches, not the one being shown
    assert len(voiced_menu.options) == 25  # 40 characters, cut to what a dropdown holds
    assert len(button.label) <= 80


async def test_the_voiced_dropdown_values_are_unique_and_never_the_shown_character():
    view, _ = await loaded_view(matches=[found(1, "Rem")])
    voiced_menu = next(c for c in view.children if isinstance(c, VoicedSelect))
    values = [o.value for o in voiced_menu.options]
    assert len(values) == len(set(values)) and str(view.character["id"]) not in values


def test_bio_has_no_trailing_spaces_where_things_were_removed():
    text = clean_bio("She is kind. ~!Secret!~\nNext line. img50(https://x.y/z.png)\nEnd")
    assert all(line == line.rstrip() for line in text.split("\n"))
    assert text == "She is kind.\nNext line.\nEnd"


async def test_the_matches_dropdown_lists_the_most_popular_first_whatever_the_name_match():
    # ranked by name first (an exact name beats a partial one) but the dropdown is by popularity
    matches = [
        found(1, "Rem", 5),  # exact name: the card
        found(2, "Rem Alpha", 1),
        found(3, "Rem Beta", 100),
        found(4, "Rem Gamma", 30),
        found(5, "Rem Delta", 0),
    ]
    details = {1: detail(1), 3: detail(3, "Rem Beta")}
    view, _ = await loaded_view(matches=matches, details=details)
    assert [value for _, value in options_of(view.children[0])] == ["3", "4", "2", "5"]


async def test_the_matches_dropdown_keeps_the_25_most_popular():
    matches = [found(i, f"Rem {i}", i) for i in range(1, 41)]  # 40 matches; popularity = id
    view, _ = await loaded_view(matches=matches, details={1: detail(1)})
    values = [int(value) for _, value in options_of(view.children[0])]
    assert values == list(range(40, 15, -1))  # 40 down to 16: the 25 most popular


async def test_a_new_card_re_sorts_the_matches_by_popularity_too():
    matches = [found(1, "Rem", 5), found(2, "Rem B", 50), found(3, "Rem C", 7)]
    view, _ = await loaded_view(matches=matches, details={1: detail(1), 2: detail(2, "Rem B")})
    await view.pick_character(make_interaction(), 2)
    assert [value for _, value in options_of(view.children[0])] == ["3", "1"]


async def test_after_picking_someone_through_other_roles_the_search_matches_go_away():
    echidna = detail(7, "Echidna", edges=[edge(40, "Re:Zero", japanese=["Inori Minase"])])
    view, _ = await loaded_view(details={1: detail(1), 2: detail(2, "Ram"), 7: echidna})
    assert any(isinstance(c, MatchSelect) for c in view.children)
    await view.pick_character(make_interaction(), 7, via_matches=False)
    assert not any(isinstance(c, MatchSelect) for c in view.children)
    assert any(isinstance(c, VoicedSelect) for c in view.children)  # Other roles carries on


async def test_the_matches_stay_hidden_even_when_other_roles_picks_one_of_the_search_results():
    # Ram was in the search, but she was reached through Other roles, so no matches are offered
    ram = detail(2, "Ram", edges=[edge(41, "Re:Zero", japanese=["Inori Minase"])])
    view, _ = await loaded_view(details={1: detail(1), 2: ram})
    await view.pick_character(make_interaction(), 2, via_matches=False)
    assert view.character["id"] == 2
    assert not any(isinstance(c, MatchSelect) for c in view.children)


async def test_once_the_search_is_left_it_is_not_offered_again():
    echidna = detail(7, "Echidna", edges=[edge(40, "Re:Zero", japanese=["Inori Minase"])])
    ram = detail(2, "Ram", edges=[edge(41, "Re:Zero", japanese=["Inori Minase"])])
    view, _ = await loaded_view(details={1: detail(1), 2: ram, 7: echidna})
    await view.pick_character(make_interaction(), 7, via_matches=False)
    await view.pick_character(make_interaction(), 2, via_matches=False)
    assert not any(isinstance(c, MatchSelect) for c in view.children)


async def test_picking_a_match_keeps_the_matches_dropdown():
    view, _ = await loaded_view()
    await view.pick_character(make_interaction(), 2, via_matches=True)
    assert [value for _, value in options_of(view.children[0])] == ["1"]

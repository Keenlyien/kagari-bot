import random

from kagari.anilist import RANDOM_CHARACTER_PAGES, AniListUnavailable
from kagari.cogs.randomchar import HEADER, MAX_TRIES, RandomCharacterCog, RandomCharacterView
from tests.conftest import make_bot, make_client, make_interaction
from tests.test_character import actor_id, detail, edge, found, staff_answer, voiced


def all_pages():
    """The same five characters on every one of the 20 pages (so any rolled page has someone)."""
    people = [found(i, f"Char {i}") for i in range(1, 6)]
    return {page: people for page in range(1, RANDOM_CHARACTER_PAGES + 1)}


def make_cog(settings, pages=None, details=None, staff=None, seed=1):
    pages = all_pages() if pages is None else pages
    details = details if details is not None else {i: detail(i, f"Char {i}") for i in range(1, 6)}
    requests = {"pages": [], "characters": []}

    def handler(query, variables):
        if "Staff(" in query:
            return (staff or {}).get(variables["id"], staff_answer())
        if "characters(sort" in query:
            requests["pages"].append(variables["page"])
            return {"Page": {"characters": pages.get(variables["page"], [])}}
        requests["characters"].append(variables["id"])
        return {"Character": details.get(variables["id"])}

    client, _, _ = make_client(handler)
    cog = RandomCharacterCog(make_bot(client, settings), rng=random.Random(seed))
    return cog, requests


async def test_roll_picks_a_character_from_a_random_page_of_the_top_1000(settings):
    cog, requests = make_cog(settings)
    character = await cog.roll(set())
    assert character["id"] in range(1, 6)
    assert all(1 <= p <= RANDOM_CHARACTER_PAGES for p in requests["pages"])
    assert RANDOM_CHARACTER_PAGES == 20  # 20 pages of 50 = the top 1,000


async def test_roll_never_returns_a_character_already_seen(settings):
    cog, _ = make_cog(settings)
    seen = set()
    for _ in range(5):
        character = await cog.roll(seen)
        assert character is not None and character["id"] not in seen
        seen.add(character["id"])
    assert seen == {1, 2, 3, 4, 5}


async def test_roll_gives_up_after_a_few_empty_pages(settings):
    cog, requests = make_cog(settings, pages={})
    assert await cog.roll(set()) is None
    assert len(requests["pages"]) == MAX_TRIES


async def test_roll_skips_a_character_that_has_vanished_and_remembers_it(settings):
    cog, requests = make_cog(
        settings, pages={p: [found(1, "Gone")] for p in range(1, 21)}, details={}
    )
    seen = set()
    assert await cog.roll(seen) is None
    assert seen == {1}
    assert requests["characters"] == [1]  # not asked for again


async def test_the_command_shows_the_character_card_with_a_roll_button(settings):
    details = {1: detail(1, "Rem", edges=[edge(10, "Re:Zero", japanese=["Inori Minase"])])}
    cog, _ = make_cog(settings, pages={p: [found(1, "Rem")] for p in range(1, 21)}, details=details)
    interaction = make_interaction()
    await cog.random_char.callback(cog, interaction)
    sent = interaction.followup.send.call_args.kwargs
    assert sent["wait"] is True
    embed = sent["embed"]
    assert embed.title == "Rem" and embed.author.name == HEADER
    assert "Re:Zero" in embed.description and "Inori Minase" in embed.description
    view = sent["view"]
    assert isinstance(view, RandomCharacterView) and view.message is not None
    assert [c.label for c in view.children if getattr(c, "label", None) == "Roll again"]
    assert 1 in view.seen


async def test_the_command_says_so_when_it_cannot_find_anyone(settings):
    cog, _ = make_cog(settings, pages={})
    interaction = make_interaction()
    await cog.random_char.callback(cog, interaction)
    assert "couldn't find a character" in interaction.followup.send.call_args.args[0]


def view_for(cog, character=None, seen=None):
    character = character or detail(1, "Char 1")
    view = RandomCharacterView(cog.bot.anilist, 42, character, cog.roll, seen or set())
    return view


def roll_button(view):
    return next(c for c in view.children if getattr(c, "label", None) == "Roll again")


async def test_roll_again_shows_a_new_character_and_remembers_it(settings):
    cog, _ = make_cog(settings)
    view = view_for(cog)
    click = make_interaction()
    await roll_button(view).callback(click)
    edited = click.edit_original_response.call_args.kwargs
    new_id = view.character["id"]
    assert new_id != 1 and edited["embed"].title == f"Char {new_id}"
    assert edited["embed"].author.name == HEADER
    assert {1, new_id} <= view.seen and view.busy is False
    assert roll_button(view) is not None  # still there after the card changed


async def test_roll_again_keeps_going_until_everyone_has_been_shown(settings):
    cog, _ = make_cog(settings)
    view = view_for(cog)
    shown = {1}
    for _ in range(4):
        await roll_button(view).callback(make_interaction())
        shown.add(view.character["id"])
    assert shown == {1, 2, 3, 4, 5}
    click = make_interaction()
    await roll_button(view).callback(click)  # nobody new left
    assert "couldn't find another" in click.followup.send.call_args.args[0]
    assert click.followup.send.call_args.kwargs["ephemeral"] is True
    click.edit_original_response.assert_not_called()


async def test_roll_again_reports_an_anilist_problem_and_keeps_the_card(settings):
    cog, _ = make_cog(settings)
    view = view_for(cog)

    async def broken(seen):
        raise AniListUnavailable("down")

    view.roll = broken
    click = make_interaction()
    await roll_button(view).callback(click)
    assert "isn't responding" in click.followup.send.call_args.args[0]
    assert view.character["id"] == 1 and view.busy is False
    click.edit_original_response.assert_not_called()


async def test_a_second_press_while_rolling_is_ignored(settings):
    cog, _ = make_cog(settings)
    view = view_for(cog)
    view.busy = True
    click = make_interaction()
    await roll_button(view).callback(click)
    click.response.defer.assert_awaited_once()
    click.edit_original_response.assert_not_called()


async def test_only_the_person_who_ran_it_can_use_the_buttons_and_the_text_names_the_command(
    settings,
):
    cog, _ = make_cog(settings)
    view = view_for(cog)
    stranger = make_interaction(user_id=7)
    assert await view.interaction_check(stranger) is False
    assert "/random-char" in stranger.response.send_message.call_args.args[0]
    assert await view.interaction_check(make_interaction(user_id=42)) is True


async def test_the_voice_actors_other_roles_still_work_and_leave_the_roll_header(settings):
    character = detail(1, "Char 1", edges=[edge(10, "Show", japanese=["Actor One"])])
    staff = {actor_id("Actor One"): staff_answer(voiced(7, "Other Role"))}
    cog, _ = make_cog(
        settings,
        details={i: detail(i, f"Char {i}") for i in range(2, 8)} | {1: character},
        staff=staff,
    )
    view = view_for(cog, character)
    await view.load_voiced()
    assert any(
        "Other roles of Actor One" in (getattr(c, "placeholder", None) or "") for c in view.children
    )
    assert view.embed().author.name == HEADER
    click = make_interaction()
    await view.pick_character(click, 7, via_matches=False)
    assert view.character["id"] == 7 and 7 in view.seen
    assert view.embed().author.name is None  # no longer a random pick
    assert roll_button(view) is not None
    await roll_button(view).callback(make_interaction())
    assert view.embed().author.name == HEADER  # rolling again brings the header back

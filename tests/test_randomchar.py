import random

from kagari.anilist import RANDOM_CHARACTER_PAGES, AniListUnavailable
from kagari.characterpool import DECK_SIZE, CharacterPool
from kagari.cogs.randomchar import HEADER, MAX_TRIES, RandomCharacterCog, RandomCharacterView
from tests.conftest import make_bot, make_client, make_interaction
from tests.test_character import actor_id, detail, edge, found, staff_answer, voiced


def all_pages():
    """The same five characters on every one of the 20 pages (so any rolled page has someone)."""
    people = [found(i, f"Char {i}") for i in range(1, 6)]
    return {page: people for page in range(1, RANDOM_CHARACTER_PAGES + 1)}


def make_cog(settings, pages=None, details=None, staff=None, seed=1, pool=None):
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
    bot = make_bot(client, settings, characters=pool)
    cog = RandomCharacterCog(bot, rng=random.Random(seed))
    return cog, requests


async def test_roll_picks_a_character_from_a_random_page_of_the_top_1000(settings):
    cog, requests = make_cog(settings)
    character = await cog.roll_from_top(set())
    assert character["id"] in range(1, 6)
    assert all(1 <= p <= RANDOM_CHARACTER_PAGES for p in requests["pages"])
    assert RANDOM_CHARACTER_PAGES == 20  # 20 pages of 50 = the top 1,000


async def test_roll_never_returns_a_character_already_seen(settings):
    cog, _ = make_cog(settings)
    seen = set()
    for _ in range(5):
        character = await cog.roll_from_top(seen)
        assert character is not None and character["id"] not in seen
        seen.add(character["id"])
    assert seen == {1, 2, 3, 4, 5}


async def test_roll_gives_up_after_a_few_empty_pages(settings):
    cog, requests = make_cog(settings, pages={})
    assert await cog.roll_from_top(set()) is None
    assert len(requests["pages"]) == MAX_TRIES


async def test_roll_skips_a_character_that_has_vanished_and_remembers_it(settings):
    cog, requests = make_cog(
        settings, pages={p: [found(1, "Gone")] for p in range(1, 21)}, details={}
    )
    seen = set()
    assert await cog.roll_from_top(seen) is None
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


def view_for(cog, character=None, seen=None, roll=None):
    character = character or detail(1, "Char 1")
    view = RandomCharacterView(
        cog.bot.anilist, 42, character, roll or cog.roll_from_top, seen or set()
    )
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


# ---------------------------------------------------------------- the per-command 1,000


def pool_of(count, seed=1, built=True):
    pool = CharacterPool(rng=random.Random(seed))
    pool.ids = list(range(1, count + 1))
    pool.complete = built
    return pool


def deck_cog(settings, count=DECK_SIZE + 500, seed=1, **kw):
    """A cog whose local list holds `count` characters, every one of them known to AniList."""
    details = {i: detail(i, f"Char {i}") for i in range(1, count + 1)}
    return make_cog(settings, pages={}, details=details, pool=pool_of(count, seed), seed=seed, **kw)


def test_a_new_deck_is_a_thousand_random_ids_of_the_pool(settings):
    cog, _ = deck_cog(settings, count=5000)
    deck = cog.new_deck()
    assert len(deck) == 1000 == len(set(deck)) and set(deck) <= set(range(1, 5001))


def test_each_new_deck_is_a_different_random_thousand(settings):
    cog, _ = deck_cog(settings, count=5000)
    first, second = cog.new_deck(), cog.new_deck()
    assert set(first) != set(second) and set(first) & set(second)
    assert max(first) > 1000  # not just the most popular


def test_there_is_no_deck_until_the_list_is_built(settings):
    cog, _ = make_cog(settings, pool=pool_of(3000, built=False))
    assert cog.new_deck() is None
    cog, _ = make_cog(settings)  # nothing downloaded yet at all
    assert cog.new_deck() is None


async def test_rolls_come_only_from_the_deck_and_never_repeat(settings):
    cog, requests = deck_cog(settings)
    deck = cog.new_deck()
    allowed, seen, shown = set(deck), set(), []
    for _ in range(20):
        character = await cog.roll(seen, deck)
        shown.append(character["id"])
        seen.add(character["id"])
    assert set(shown) <= allowed and len(set(shown)) == 20
    assert requests["pages"] == []  # no page of the top 1,000 was asked for
    assert requests["characters"] == shown  # one AniList request per roll


async def test_rolling_is_random_order_not_most_popular_first(settings):
    cog, _ = deck_cog(settings, count=5000)
    deck = cog.new_deck()
    ids = [(await cog.roll(set(), deck))["id"] for _ in range(20)]
    assert ids != sorted(ids) and max(ids) > 1000


async def test_a_command_keeps_its_deck_for_every_roll_and_the_next_command_draws_a_new_one(
    settings,
):
    cog, _ = deck_cog(settings, count=5000)
    decks = []
    original = cog.new_deck

    def spy():
        decks.append(original())
        return decks[-1]

    cog.new_deck = spy
    for _ in range(2):
        interaction = make_interaction()
        await cog.random_char.callback(cog, interaction)
        view = interaction.followup.send.call_args.kwargs["view"]
        for _ in range(5):
            await roll_button(view).callback(make_interaction())
    assert len(decks) == 2  # one draw per command, not one per roll
    assert set(decks[0]) != set(decks[1])


async def test_the_view_rolls_from_the_commands_deck(settings):
    cog, requests = deck_cog(settings)
    interaction = make_interaction()
    await cog.random_char.callback(cog, interaction)
    view = interaction.followup.send.call_args.kwargs["view"]
    first = view.character["id"]
    deck_ids = {first}
    for _ in range(5):
        await roll_button(view).callback(make_interaction())
        deck_ids.add(view.character["id"])
    assert len(deck_ids) == 6 and requests["pages"] == []
    assert view.seen >= deck_ids


async def test_a_used_up_deck_is_replaced_by_a_new_random_set(settings):
    cog, _ = deck_cog(settings, count=8)
    cog.new_deck = lambda: list(range(1, 9))  # what the next draw would give
    deck = cog.new_deck()
    seen, shown = set(), []
    for _ in range(8):
        character = await cog.roll(seen, deck)
        shown.append(character["id"])
        seen.add(character["id"])
    assert sorted(shown) == list(range(1, 9)) and deck == []
    again = await cog.roll(seen, deck)  # the ninth roll: a new set, so it carries on
    assert again["id"] in range(1, 9) and len(deck) == 7
    assert len(seen) == 0  # the new set starts afresh


async def test_characters_opened_through_other_roles_are_skipped_by_the_deck(settings):
    cog, _ = deck_cog(settings, count=6)
    deck = [1, 2, 3]  # popped from the end
    character = await cog.roll({3, 2}, deck)
    assert character["id"] == 1 and deck == []


async def test_vanished_characters_are_skipped_a_few_at_a_time(settings):
    cog, requests = make_cog(
        settings, pages={}, details={4: detail(4, "Char 4")}, pool=pool_of(1000)
    )
    seen = set()
    character = await cog.roll(seen, [4, 3, 2])  # 2 and 3 are gone from AniList
    assert character["id"] == 4 and seen == {2, 3}
    assert requests["characters"] == [2, 3, 4]
    gone = set()
    assert await cog.roll(gone, [4, 7, 8, 9]) is None  # MAX_TRIES vanished ones in a row
    assert gone == {7, 8, 9} and MAX_TRIES == 3


async def test_an_empty_deck_and_nothing_to_draw_gives_up(settings):
    cog, _ = make_cog(settings, pages={}, pool=pool_of(10, built=False))
    assert await cog.roll(set(), []) is None


async def test_the_command_falls_back_to_the_top_1000_while_the_list_is_building(settings):
    cog, requests = make_cog(settings, pool=pool_of(3000, built=False))
    interaction = make_interaction()
    await cog.random_char.callback(cog, interaction)
    view = interaction.followup.send.call_args.kwargs["view"]
    assert requests["pages"] and view.character["id"] in range(1, 6)
    await roll_button(view).callback(make_interaction())
    assert view.character["id"] in range(1, 6)


def test_a_deck_is_drawn_with_the_cogs_own_random_source(settings):
    """Same seed for the cog gives the same deck, whatever the list's own random source is."""
    first, _ = deck_cog(settings, count=5000, seed=7)
    second, _ = deck_cog(settings, count=5000, seed=7)
    second.bot.characters._rng = random.Random(99)  # a different one inside the list
    assert first.new_deck() == second.new_deck()

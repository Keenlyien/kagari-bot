import random

import pytest

from kagari.characterpool import MIN_GUESS_NAMES, CharacterPool
from kagari.cogs.guesscharacter import (
    MAX_TRIES,
    GuessCharacterCog,
    build_question,
    hidden_names,
    hidden_titles,
    make_clue,
    redact_spellings,
    spelling_pattern,
)
from kagari.cogs.trivia import MAX_CLUE_CHARS, MIN_CLUE_CHARS, OPTIONS
from kagari.db import GUESS_CHARACTER, TRIVIA, GameStats, StatsUnavailable
from kagari.errors import TriviaUnavailable
from tests.conftest import make_bot, make_client, make_interaction
from tests.test_character import detail, edge

BIO = (
    "Rem is a maid who serves in the Roswaal mansion. She is devoted to Subaru and fights "
    "with a morning star whenever somebody she loves is in danger."
)


def character(id=1, name="Rem Ram", description=BIO, **extra):
    return detail(
        id,
        name,
        description=description,
        edges=[edge(10, "Re:Zero kara Hajimeru Isekai Seikatsu", year=2016)],
        **extra,
    )


def make_pool(count=60, **kw):
    pool = CharacterPool(rng=random.Random(5), **kw)
    pool.ids = list(range(1, count + 1))
    pool.names = {i: f"Person {i}" for i in pool.ids}
    pool.complete = True
    return pool


def make_cog(settings, details=None, pool=None, seed=1):
    pool = make_pool(1000) if pool is None else pool
    details = details if details is not None else {}

    def handler(query, variables):
        found = details.get(variables["id"])
        return {"Character": found}

    client, session, _ = make_client(handler)
    session.requests = []
    cog = GuessCharacterCog(make_bot(client, settings, characters=pool), rng=random.Random(seed))
    return cog, pool


async def start_round(cog, user_id=42):
    embed, view = await cog.new_round(user_id)
    view.message = make_interaction().followup.send.return_value
    return embed, view


def all_details(count=1000):
    return {i: character(i, f"Person {i}") for i in range(1, count + 1)}


# ---------------------------------------------------------------- the clue


def test_the_clue_hides_the_name_its_parts_nicknames_and_every_show():
    text = (
        "Rem, also called Remrem or Blue Demon, is a maid. Ram is her sister. Rem lives in "
        "the world of Re:Zero kara Hajimeru Isekai Seikatsu and loves Subaru very much, always."
    )
    c = character(description=text)
    c["name"]["alternative"] = ["Remrem", "Blue Demon"]
    clue = make_clue(c)
    for banned in ("Rem ", "Remrem", "Blue Demon", "Ram", "Re:Zero kara", "Re:Zero"):
        assert banned.lower() not in clue.lower(), banned
    assert "▢▢▢" in clue and "Subaru" in clue


def test_hidden_names_and_titles_list_everything_that_could_give_it_away():
    c = character(name="Rem Ram")
    c["name"]["alternative"] = ["Remrem"]
    assert set(hidden_names(c)) >= {"Rem Ram", "レム", "Remrem", "Rem", "Ram"}
    assert "Re:Zero kara Hajimeru Isekai Seikatsu" in hidden_titles(c)
    short = character(name="Ai Yu")
    assert "Ai" not in hidden_names(short)  # two letters would blank out ordinary words


def test_fact_sheet_lines_and_spoilers_are_dropped_from_the_clue():
    text = (
        "__Age:__ 17\nHeight: 162 cm\nRace: Hanyou (Half Phantom, Half Human)\n\n"
        + BIO
        + " ~!She dies at the end of the story!~"
    )
    clue = make_clue(character(name="Someone Else", description=text))
    assert "Height" not in clue and "Age" not in clue and "Race" not in clue
    assert "dies" not in clue and "devoted to Subaru" in clue
    assert "**" not in clue and "__" not in clue


def test_the_clue_is_shortened():
    clue = make_clue(character(name="Someone Else", description=BIO * 10))
    assert len(clue) <= MAX_CLUE_CHARS


# ---------------------------------------------------------------- the question


def test_a_question_has_four_different_names_including_the_answer():
    pool = make_pool()
    for seed in range(25):
        q = build_question(character(5, "Person 5"), pool, random.Random(seed))
        ids = [i for i, _ in q.options]
        labels = [label.casefold() for _, label in q.options]
        assert len(q.options) == OPTIONS and len(set(ids)) == 4 and len(set(labels)) == 4
        assert q.answer_id == 5 and 5 in ids and "Person 5" in [label for _, label in q.options]
        assert q.heading == "🎭 Guess the character" and q.command == "/guess-character"
        assert q.prompt == "Who is this character?"


def test_the_question_names_the_show_and_year_for_the_reveal():
    q = build_question(character(5, "Person 5"), make_pool(), random.Random(1))
    assert q.detail == "From **Re:Zero kara Hajimeru Isekai Seikatsu** (2016)"
    assert q.cover_url == "https://img.example/5.jpg"
    assert q.answer_url == "https://anilist.co/character/5"
    no_year = character(5, "Person 5")
    no_year["media"]["edges"] = [edge(10, "Some Show", year=None)]
    assert build_question(no_year, make_pool(), random.Random(1)).detail == "From **Some Show**"


def test_a_character_with_a_short_bio_or_too_few_wrong_names_makes_no_question():
    pool = make_pool()
    assert (
        build_question(character(5, "Person 5", description="Short."), pool, random.Random(1))
        is None
    )
    assert len(BIO) > MIN_CLUE_CHARS
    tiny = make_pool(3)
    assert build_question(character(2, "Person 2"), tiny, random.Random(1)) is None


def test_long_names_fit_a_button_label():
    pool = make_pool()
    pool.names[7] = "X" * 200
    q = build_question(character(5, "Y" * 200), pool, random.Random(1))
    assert all(len(label) <= 80 for _, label in q.options)


# ---------------------------------------------------------------- a round


async def test_a_round_draws_the_character_from_the_list_and_asks_one_request(settings):
    cog, pool = make_cog(settings, all_details())
    embed, view = await start_round(cog)
    assert embed.title == "🎭 Guess the character" and "Who is this character?" in embed.description
    assert view.question.answer_id in pool.ids and len(view.children) == 4
    assert len(cog.bot.anilist._session.calls) == 1  # no request for the wrong answers


async def test_rounds_differ_and_do_not_always_pick_the_most_popular(settings):
    cog, _ = make_cog(settings, all_details(), pool=make_pool(1000))
    answers = {(await start_round(cog))[1].question.answer_id for _ in range(15)}
    assert len(answers) > 8 and max(answers) > 100


class Scripted:
    """Picks the given ids one after the other, like a draw that happens to hit them."""

    def __init__(self, picks):
        self.picks = iter(picks)
        self._rng = random.Random(1)

    def choice(self, seq):
        return next(self.picks)

    def shuffle(self, items):
        self._rng.shuffle(items)


async def test_a_vanished_character_is_skipped(settings):
    details = {500: character(500, "Person 500")}  # 1 and 2 are gone from AniList
    cog, _ = make_cog(settings, details)
    cog.rng = Scripted([1, 2, 500])
    _, view = await start_round(cog)
    assert view.question.answer_id == 500
    assert len(cog.bot.anilist._session.calls) == 3


async def test_giving_up_after_a_few_tries_says_so(settings):
    cog, _ = make_cog(
        settings, {i: character(i, f"Person {i}", description="Short.") for i in range(1, 1001)}
    )
    with pytest.raises(TriviaUnavailable, match="couldn't put a question together"):
        await cog.new_round(42)
    assert len(cog.bot.anilist._session.calls) == MAX_TRIES


async def test_before_the_list_is_built_the_round_says_to_wait(settings):
    unfinished = make_pool(1000)
    unfinished.complete = False
    unnamed = make_pool(1000)
    unnamed.names = {}  # a version-1 file: ids only
    few = make_pool(1000)
    few.names = {i: f"P{i}" for i in range(1, MIN_GUESS_NAMES)}
    for pool in (CharacterPool(), unfinished, unnamed, few):
        cog, _ = make_cog(settings, pool=pool)
        with pytest.raises(TriviaUnavailable, match="still building my list of characters"):
            await cog.new_round(42)
        assert cog.bot.anilist._session.calls == []


# ---------------------------------------------------------------- answering


async def test_a_right_answer_reveals_the_character_and_is_saved(settings):
    cog, _ = make_cog(settings, all_details())
    _, view = await start_round(cog)
    right = next(c for c in view.children if c.media_id == view.question.answer_id)
    interaction = make_interaction()
    await right.callback(interaction)
    embed = interaction.response.edit_message.call_args.kwargs["embed"]
    assert embed.title == "✅ Correct!"
    assert f"**{view.question.answer_title}**" in embed.description
    assert "From **Re:Zero kara Hajimeru Isekai Seikatsu** (2016)" in embed.description
    assert cog.streaks.get(42) == (1, 1)
    assert await cog.bot.stats.get(42, GUESS_CHARACTER) == GameStats(1, 1, 1)
    assert await cog.bot.stats.get(42, TRIVIA) is None  # kept apart from /trivia


async def test_a_wrong_answer_breaks_the_streak_and_next_starts_a_new_round(settings):
    cog, _ = make_cog(settings, all_details())
    cog.streaks.record(42, True)
    _, view = await start_round(cog)
    wrong = next(c for c in view.children if c.media_id != view.question.answer_id)
    interaction = make_interaction()
    await wrong.callback(interaction)
    assert interaction.response.edit_message.call_args.kwargs["embed"].title == "❌ Not quite!"
    assert cog.streaks.get(42) == (0, 1)
    assert await cog.bot.stats.get(42, GUESS_CHARACTER) == GameStats(0, 0, 1)
    nxt = next(c for c in view.children if c.label == "Next question")
    again = make_interaction()
    await nxt.callback(again)
    embed = again.edit_original_response.call_args.kwargs["embed"]
    assert embed.title == "🎭 Guess the character"


async def test_someone_else_is_pointed_to_the_right_command(settings):
    cog, _ = make_cog(settings, all_details())
    _, view = await start_round(cog)
    stranger = make_interaction(user_id=7)
    assert await view.interaction_check(stranger) is False
    assert "/guess-character" in stranger.response.send_message.call_args.args[0]


async def test_a_timed_out_round_is_saved_as_a_miss(settings):
    cog, _ = make_cog(settings, all_details())
    _, view = await start_round(cog)
    await view.on_timeout()
    assert await cog.bot.stats.get(42, GUESS_CHARACTER) == GameStats(0, 0, 1)


async def test_a_broken_database_never_breaks_a_round(settings):
    class Broken:
        async def record_round(self, *args, **kwargs):
            raise StatsUnavailable()

    cog, _ = make_cog(settings, all_details())
    cog.bot.stats = Broken()
    _, view = await start_round(cog)
    right = next(c for c in view.children if c.media_id == view.question.answer_id)
    interaction = make_interaction()
    await right.callback(interaction)
    assert interaction.response.edit_message.call_args.kwargs["embed"].title == "✅ Correct!"


async def test_the_command_sends_the_round(settings):
    cog, _ = make_cog(settings, all_details())
    interaction = make_interaction()
    await cog.guess_character.callback(cog, interaction)
    interaction.response.defer.assert_awaited_once()
    kwargs = interaction.followup.send.call_args.kwargs
    assert kwargs["embed"].title == "🎭 Guess the character" and kwargs["wait"] is True
    assert kwargs["view"].message is interaction.followup.send.return_value


def test_the_right_answer_is_not_always_in_the_same_place():
    positions = set()
    for seed in range(30):
        q = build_question(character(5, "Person 5"), make_pool(), random.Random(seed))
        positions.add([i for i, _ in q.options].index(5))
    assert positions == {0, 1, 2, 3}


def test_bold_text_in_a_bio_is_plain_in_the_clue():
    text = BIO + " She is __very__ kind and **really** strong."
    clue = make_clue(character(5, "Someone Else", description=text))
    assert "very kind and really strong" in clue and "**" not in clue and "__" not in clue


def test_every_button_label_fits_even_when_all_the_names_are_long():
    pool = make_pool()
    pool.names = {i: f"{'N' * 200}{i}" for i in pool.ids}
    q = build_question(character(5, "Y" * 200), pool, random.Random(1))
    assert len(q.options) == 4 and all(len(label) <= 80 for _, label in q.options)


# ---------------------------------------------------------------- other spellings of a name


def test_a_bio_that_spells_the_name_differently_is_still_hidden():
    """The real giveaway: the name is Sentarou, the bio says Sentaro."""
    text = (
        "Sentaro is a wild 1st-year high school student who meets Kaoru at Higashi High School. "
        "Sentaro's strength is prodigious and everyone fears Sentarou, even the teachers."
    )
    clue = make_clue(character(5, "Sentarou Kawabuchi", description=text))
    assert "sentaro" not in clue.lower() and "sentarou" not in clue.lower()
    assert clue.count("▢▢▢") >= 3 and "Kaoru" in clue and "wild 1st-year" in clue


@pytest.mark.parametrize(
    ("name", "written"),
    [
        ("Sentarou", "Sentaro"),
        ("Sentaro", "Sentarou"),
        ("Sentarou", "Sentarō"),
        ("Shūichi", "Shuuichi"),
        ("Shuuichi", "Shuichi"),
        ("Shuichi", "Shūichi"),
        ("Yuuki", "Yuki"),
        ("Ryouta", "Ryota"),
        ("Ootori", "Otori"),
        ("Jouji", "Johji"),
        ("Johji", "Jouji"),
        ("Keekichi", "Kekichi"),
        ("Kekichi", "Keekichi"),
        ("Haruka", "Haruuka"),
        ("Kaoru", "KAORU"),
    ],
)
def test_the_usual_romanization_variants_are_masked(name, written):
    assert redact_spellings(f"They call {written} the best.", [name]) == "They call ▢▢▢ the best."


def test_other_words_and_short_names_are_left_alone():
    text = "Rain falls on a ran-down inn; Ai and Rem walk on."
    assert redact_spellings(text, ["Ran"]) == "Rain falls on a ▢▢▢-down inn; Ai and Rem walk on."
    assert redact_spellings(text, ["Ai", " ", ""]) == text  # under three letters: not masked
    assert redact_spellings("Sentarous", ["Sentarou"]) == "Sentarous"  # whole words only


def test_a_possessive_or_punctuation_does_not_hide_the_name():
    text = "Sentaro's friend asked: where is Sentaro? (Sentaro!)"
    assert redact_spellings(text, ["Sentarou"]) == "▢▢▢'s friend asked: where is ▢▢▢? (▢▢▢!)"


def test_spelling_patterns_ignore_case_and_accents():
    assert (
        spelling_pattern("Shūichi") == spelling_pattern("SHUUICHI") == spelling_pattern("shuichi")
    )


def test_the_first_name_alone_in_a_different_spelling_is_hidden_in_a_real_round():
    text = "Kawabuchi-kun, called Sentaro by his friends, is gentle. " + BIO
    q = build_question(
        character(5, "Sentarou Kawabuchi", description=text), make_pool(), random.Random(1)
    )
    assert "Sentaro" not in q.clue and "Kawabuchi" not in q.clue

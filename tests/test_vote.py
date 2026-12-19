import asyncio
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from kagari.cogs.lookup import LookupCog
from kagari.cogs.vote import (
    DEFAULT_MINUTES,
    ENDED,
    MAX_MINUTES,
    ONLY_STARTER,
    VoteCog,
    VoteInputError,
    VoteView,
    bar,
    build_vote_embed,
    join_names,
    leaders,
    parse_options,
    plural,
    result_text,
    split_current,
    suggestion_choices,
    tally,
)
from tests.conftest import make_bot, make_client, make_interaction
from tests.test_lookup import catalog_with

NAMES = ["Frieren", "Mushishi", "Cowboy Bebop"]


# ---------------------------------------------------------------- reading the typed list


def test_the_list_is_split_on_commas_and_tidied():
    assert parse_options("  Frieren ,Mushishi,   Cowboy   Bebop ") == NAMES


def test_empty_pieces_and_repeats_are_dropped_ignoring_case():
    assert parse_options("Frieren,, ,frieren, FRIEREN ,Mushishi") == ["Frieren", "Mushishi"]


@pytest.mark.parametrize("text", ["Frieren", "Frieren, frieren", ",,,", " , "])
def test_fewer_than_two_different_shows_is_refused_with_an_example(text):
    with pytest.raises(VoteInputError, match=r"/vote Frieren, Mushishi"):
        parse_options(text)


def test_five_shows_are_fine_and_six_are_not():
    assert len(parse_options("a,b,c,d,e")) == 5
    with pytest.raises(VoteInputError, match="at most 5"):
        parse_options("a,b,c,d,e,f")


def test_a_title_longer_than_a_button_label_is_refused():
    assert parse_options("x" * 80 + ",b") == ["x" * 80, "b"]
    with pytest.raises(VoteInputError, match="at most 80"):
        parse_options("x" * 81 + ",b")


# ---------------------------------------------------------------- counting and wording


def test_tally_counts_votes_per_show_in_order():
    assert tally(NAMES, {1: 0, 2: 2, 3: 2, 4: 2}) == [1, 0, 3]
    assert tally(NAMES, {}) == [0, 0, 0]


def test_leaders_are_the_shows_with_the_most_votes_and_none_without_votes():
    assert leaders([1, 3, 2]) == [1]
    assert leaders([2, 0, 2]) == [0, 2]
    assert leaders([0, 0, 0]) == []
    assert leaders([]) == []


def test_plural():
    assert (plural(0), plural(1), plural(2)) == ("0 votes", "1 vote", "2 votes")


def test_join_names_reads_like_a_sentence_and_neutralises_markdown():
    assert join_names(["A"]) == "**A**"
    assert join_names(["A", "B"]) == "**A** and **B**"
    assert join_names(["A", "B", "C"]) == "**A**, **B** and **C**"
    assert join_names(["*A*"]) == "**\\*A\\***"


def test_the_announcement_names_the_winner():
    assert result_text(NAMES, [1, 3, 2]) == "🏆 **Mushishi** wins the vote with 3 votes!"
    assert result_text(NAMES, [0, 1, 0]) == "🏆 **Mushishi** wins the vote with 1 vote!"


def test_the_announcement_names_every_show_in_a_tie():
    assert result_text(NAMES, [2, 1, 2]) == (
        "🤝 It's a tie between **Frieren** and **Cowboy Bebop** with 2 votes each!"
    )
    assert "**Mushishi**" in result_text(NAMES, [1, 1, 1])


def test_the_announcement_when_nobody_voted():
    assert result_text(NAMES, [0, 0, 0]) == "😴 Nobody voted, so there's no winner."


def test_the_bar_fills_in_proportion_and_is_empty_without_votes():
    assert bar(0, 0) == "░" * 10
    assert bar(5, 10) == "█" * 5 + "░" * 5
    assert bar(10, 10) == "█" * 10
    assert bar(1, 3) == "█" * 3 + "░" * 7
    assert bar(1, 6) == "█" * 2 + "░" * 8  # 1.67 rounds up


# ---------------------------------------------------------------- the card


def card(counts, **kwargs):
    kwargs = {"starter": "Alex", "closes_at": 1_800_000_000, **kwargs}
    return build_vote_embed(NAMES, counts, **kwargs)


def test_an_open_card_lists_every_show_with_its_votes_and_share():
    embed = card([1, 3, 0])
    text = embed.description
    assert embed.title == "🗳️ What should we watch?"
    assert "**1. Frieren**\n" + bar(1, 4) + " 1 vote (25%)" in text
    assert "**2. Mushishi**\n" + bar(3, 4) + " 3 votes (75%)" in text
    assert "**3. Cowboy Bebop**\n" + bar(0, 4) + " 0 votes (0%)" in text
    assert "Closes <t:1800000000:R>" in text and "Started by Alex" in text
    assert "🏆" not in text
    assert embed.footer.text == "Tap a show to vote"


def test_percentages_are_rounded_not_cut():
    assert "2 votes (67%)" in card([2, 1, 0]).description


def test_the_card_changes_colour_when_the_vote_closes():
    assert card([1, 0, 0]).color != card([1, 0, 0], closed=True).color


def test_a_card_without_votes_shows_no_percentages():
    assert "%" not in card([0, 0, 0]).description


def test_a_closed_card_crowns_the_winner_and_counts_the_votes():
    embed = card([1, 3, 0], closed=True)
    assert embed.title == "🗳️ Vote closed"
    assert "**2. Mushishi** 🏆" in embed.description
    assert embed.description.count("🏆") == 1
    assert "Closed" in embed.description and "Closes" not in embed.description
    assert embed.footer.text == "4 votes cast"


def test_a_closed_card_crowns_every_tied_show_but_nobody_when_there_are_no_votes():
    assert card([2, 0, 2], closed=True).description.count("🏆") == 2
    assert "🏆" not in card([0, 0, 0], closed=True).description


def test_markdown_in_titles_and_the_starters_name_is_neutralised():
    embed = build_vote_embed(["**bold**", "b"], [0, 0], starter="_me_", closes_at=1)
    assert "\\*\\*bold\\*\\*" in embed.description and "\\_me\\_" in embed.description


# ---------------------------------------------------------------- the buttons


def make_view(names=None, owner=42, minutes=60, **kwargs):
    return VoteView(names or list(NAMES), owner, "Alex", minutes, **kwargs)


def rows(view):
    return [[child["label"] for child in row["components"]] for row in view.to_components()]


def test_one_button_per_show_with_its_count_and_end_vote_on_its_own_row():
    view = make_view()
    assert rows(view) == [["Frieren · 0", "Mushishi · 0", "Cowboy Bebop · 0"], ["End vote"]]


def test_five_shows_fit_on_one_row():
    view = make_view(list("abcde"))
    assert [len(r) for r in rows(view)] == [5, 1]


def test_a_long_title_is_cut_on_the_button_but_the_count_stays():
    view = make_view(["x" * 80, "b"])
    label = rows(view)[0][0]
    assert len(label) <= 80 and label.endswith(" · 0")


async def press(view, index, user=1):
    interaction = make_interaction(user_id=user)
    await view.buttons[index].callback(interaction)
    return interaction


def private_note(interaction):
    call = interaction.followup.send.call_args
    assert call.kwargs["ephemeral"] is True
    return call.args[0]


async def test_a_vote_is_counted_shown_and_confirmed_privately():
    view = make_view()
    interaction = await press(view, 1)
    assert view.votes == {1: 1}
    assert rows(view)[0] == ["Frieren · 0", "Mushishi · 1", "Cowboy Bebop · 0"]
    shown = interaction.response.edit_message.call_args.kwargs
    assert shown["view"] is view and "1 vote (100%)" in shown["embeds"][0].description
    assert private_note(interaction) == "You voted for **Mushishi**."


async def test_a_second_person_adds_to_the_same_show():
    view = make_view()
    await press(view, 1, user=1)
    await press(view, 1, user=2)
    assert view.counts() == [0, 2, 0]


async def test_tapping_another_show_moves_the_vote():
    view = make_view()
    await press(view, 0)
    interaction = await press(view, 2)
    assert view.counts() == [0, 0, 1] and view.votes == {1: 2}
    assert private_note(interaction) == (
        "You moved your vote from **Frieren** to **Cowboy Bebop**."
    )


async def test_tapping_the_same_show_again_takes_the_vote_back():
    view = make_view()
    await press(view, 0)
    interaction = await press(view, 0)
    assert view.votes == {} and view.counts() == [0, 0, 0]
    assert rows(view)[0][0] == "Frieren · 0"
    assert private_note(interaction) == "Your vote for **Frieren** was removed."


async def test_the_starter_can_vote_like_anyone_else():
    view = make_view(owner=42)
    await press(view, 2, user=42)
    assert view.votes == {42: 2}


async def test_votes_at_the_same_moment_are_all_counted():
    view = make_view()
    await asyncio.gather(*(press(view, i % 3, user=i) for i in range(30)))
    assert view.counts() == [10, 10, 10] and len(view.votes) == 30


async def test_a_name_with_markdown_is_neutralised_in_the_private_note():
    view = make_view(["*a*", "b"])
    interaction = await press(view, 0)
    assert private_note(interaction) == "You voted for **\\*a\\***."


# ---------------------------------------------------------------- ending


async def test_only_the_starter_can_end_the_vote():
    view = make_view(owner=42)
    stranger = make_interaction(user_id=7)
    await view.end_button.callback(stranger)
    stranger.response.send_message.assert_awaited_once_with(ONLY_STARTER, ephemeral=True)
    stranger.response.edit_message.assert_not_awaited()
    assert not view.closed


async def test_ending_shows_the_final_card_without_buttons_and_announces_the_winner():
    view = make_view(owner=42)
    await press(view, 1, user=1)
    await press(view, 1, user=2)
    await press(view, 0, user=3)
    interaction = make_interaction(user_id=42)
    await view.end_button.callback(interaction)
    final = interaction.response.edit_message.call_args.kwargs
    assert final["view"] is None
    assert final["embeds"][0].title == "🗳️ Vote closed"
    assert "**2. Mushishi** 🏆" in final["embeds"][0].description
    announcement = interaction.followup.send.call_args
    assert announcement.args[0] == "🏆 **Mushishi** wins the vote with 2 votes!"
    assert not announcement.kwargs.get("ephemeral")
    assert announcement.kwargs["allowed_mentions"].everyone is False
    assert view.closed and view.is_finished()


async def test_a_tie_and_an_empty_vote_are_announced():
    tied = make_view(owner=42)
    await press(tied, 0, user=1)
    await press(tied, 1, user=2)
    interaction = make_interaction(user_id=42)
    await tied.end_button.callback(interaction)
    assert interaction.followup.send.call_args.args[0].startswith("🤝 It's a tie")
    empty = make_view(owner=42)
    interaction = make_interaction(user_id=42)
    await empty.end_button.callback(interaction)
    assert interaction.followup.send.call_args.args[0] == "😴 Nobody voted, so there's no winner."


async def test_a_vote_after_the_end_is_refused_and_not_counted():
    view = make_view(owner=42)
    await press(view, 0)
    await view.end_button.callback(make_interaction(user_id=42))
    late = await press(view, 1, user=9)
    late.response.send_message.assert_awaited_once_with(ENDED, ephemeral=True)
    late.response.edit_message.assert_not_awaited()
    assert view.counts() == [1, 0, 0]


async def test_ending_twice_announces_once():
    view = make_view(owner=42)
    first, second = make_interaction(user_id=42), make_interaction(user_id=42)
    await view.end_button.callback(first)
    await view.end_button.callback(second)
    second.response.send_message.assert_awaited_once_with(ENDED, ephemeral=True)
    second.response.edit_message.assert_not_awaited()
    second.followup.send.assert_not_awaited()
    first.followup.send.assert_awaited_once()


async def test_ending_by_button_stops_the_timer():
    release = asyncio.Event()

    async def sleep(seconds):
        await release.wait()

    view = make_view(owner=42, sleep=sleep)
    view.start(MagicMock(id=5), MagicMock())
    timer = view.timer
    await view.end_button.callback(make_interaction(user_id=42))
    await asyncio.sleep(0)
    assert timer.cancelled()


def posted_view(**kwargs):
    """A vote whose message was posted in a channel, with a timer that waits to be released."""
    release = asyncio.Event()
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        await release.wait()

    channel = MagicMock()
    partial = MagicMock(edit=AsyncMock())
    channel.get_partial_message.return_value = partial
    channel.send = AsyncMock()
    message = MagicMock(id=555, edit=AsyncMock())
    view = make_view(sleep=sleep, **kwargs)
    view.start(message, channel)
    return view, release, slept, channel, partial, message


async def test_the_timer_waits_for_the_chosen_minutes_then_closes_the_vote():
    view, release, slept, channel, partial, message = posted_view(minutes=90)
    await asyncio.sleep(0)
    assert slept == [90 * 60] and not view.closed
    await press(view, 2)
    release.set()
    await view.timer
    assert view.closed and view.is_finished()
    final = partial.edit.call_args.kwargs
    assert final["view"] is None and final["embeds"][0].title == "🗳️ Vote closed"
    channel.get_partial_message.assert_called_once_with(555)
    channel.send.assert_awaited_once()
    assert channel.send.call_args.args[0] == "🏆 **Cowboy Bebop** wins the vote with 1 vote!"
    assert channel.send.call_args.kwargs["allowed_mentions"].everyone is False


async def test_the_timer_edits_the_channel_message_not_the_commands_reply_link():
    """That link stops working 15 minutes after the command, and a vote can run for 24 hours."""
    view, release, _, _, partial, message = posted_view()
    release.set()
    await view.timer
    message.edit.assert_not_awaited()
    partial.edit.assert_awaited_once()


async def test_without_a_channel_the_timer_falls_back_to_the_message():
    release = asyncio.Event()

    async def sleep(seconds):
        await release.wait()

    view = make_view(sleep=sleep)
    message = MagicMock(id=5, edit=AsyncMock())
    view.start(message, None)
    release.set()
    await view.timer
    message.edit.assert_awaited_once()
    assert view.closed


async def test_a_message_that_can_no_longer_be_edited_never_breaks_the_close():
    view, release, _, channel, partial, _ = posted_view()
    partial.edit.side_effect = discord.HTTPException(MagicMock(status=404), "gone")
    release.set()
    await view.timer
    assert view.closed and view.is_finished()


async def test_a_vote_that_was_never_posted_can_still_be_closed():
    view = make_view()
    await view.close()
    assert view.closed


async def test_a_failed_press_reply_during_ending_still_closes_the_vote():
    view = make_view(owner=42)
    interaction = make_interaction(user_id=42)
    interaction.response.edit_message.side_effect = discord.HTTPException(
        MagicMock(status=404), "gone"
    )
    await view.end_button.callback(interaction)
    assert view.closed


async def test_the_timer_does_not_stretch_when_people_press_buttons():
    """Discord restarts a view's own timeout on every press, so the vote has none."""
    assert make_view().timeout is None


def test_the_closing_time_is_shown_as_a_discord_timestamp():
    view = make_view(minutes=30, clock=lambda: 1_000.0)
    assert view.closes_at == 1_000 + 30 * 60
    assert f"<t:{1_000 + 1800}:R>" in view.embed().description


# ---------------------------------------------------------------- the command


def command_interaction(user_id=42, name="Alex"):
    interaction = make_interaction(user_id=user_id)
    interaction.user.display_name = name
    message = MagicMock(id=77, edit=AsyncMock())
    interaction.original_response = AsyncMock(return_value=message)
    interaction.channel = MagicMock()
    interaction.channel.get_partial_message.return_value = MagicMock(edit=AsyncMock())
    interaction.channel.send = AsyncMock()
    return interaction, message


async def run_vote(cog, interaction, shows, minutes=None):
    await VoteCog.vote.callback(cog, interaction, shows, minutes)


async def test_the_command_posts_the_vote_publicly_and_starts_the_timer(settings):
    cog = VoteCog(make_bot(None, settings))
    interaction, message = command_interaction()
    await run_vote(cog, interaction, "Frieren, Mushishi, Cowboy Bebop")
    sent = interaction.response.send_message.call_args.kwargs
    assert not sent.get("ephemeral")
    assert sent["allowed_mentions"].everyone is False
    view = sent["view"]
    assert isinstance(view, VoteView) and view.names == NAMES
    assert view.owner_id == 42 and view.starter == "Alex"
    assert view.duration == DEFAULT_MINUTES * 60
    assert view.message is message and view.channel is interaction.channel
    assert view.timer is not None and view in cog.views
    await cog.cog_unload()
    await asyncio.sleep(0)


async def test_the_chosen_minutes_are_used(settings):
    cog = VoteCog(make_bot(None, settings))
    interaction, _ = command_interaction()
    await run_vote(cog, interaction, "a, b", minutes=5)
    view = interaction.response.send_message.call_args.kwargs["view"]
    assert view.duration == 300
    await cog.cog_unload()


async def test_unusable_input_is_answered_privately_and_starts_nothing(settings):
    cog = VoteCog(make_bot(None, settings))
    interaction, _ = command_interaction()
    await run_vote(cog, interaction, "just one")
    interaction.response.send_message.assert_awaited_once()
    call = interaction.response.send_message.call_args
    assert "at least two" in call.args[0] and call.kwargs["ephemeral"] is True
    interaction.original_response.assert_not_awaited()
    assert not cog.views


async def test_a_finished_vote_leaves_the_cogs_list(settings):
    cog = VoteCog(make_bot(None, settings))
    interaction, _ = command_interaction()
    await run_vote(cog, interaction, "a, b")
    view = interaction.response.send_message.call_args.kwargs["view"]
    await view.end_button.callback(make_interaction(user_id=42))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert view not in cog.views


async def test_unloading_cancels_every_open_timer(settings):
    cog = VoteCog(make_bot(None, settings))
    timers = []
    for _ in range(2):
        interaction, _ = command_interaction()
        await run_vote(cog, interaction, "a, b")
        timers.append(interaction.response.send_message.call_args.kwargs["view"].timer)
    await cog.cog_unload()
    await asyncio.sleep(0)
    assert all(t.cancelled() for t in timers) and not cog.views


def test_the_limits_match_what_the_command_promises():
    assert (DEFAULT_MINUTES, MAX_MINUTES) == (60, 1440)


# ---------------------------------------------------------------- suggestions while typing


@pytest.mark.parametrize(
    ("text", "previous", "typed"),
    [
        ("", [], ""),
        ("danmachi", [], "danmachi"),
        ("  dan   machi ", [], "dan machi"),
        ("Frieren, dan", ["Frieren"], "dan"),
        ("Frieren,Mushishi ,  one pi", ["Frieren", "Mushishi"], "one pi"),
        ("Frieren, , ,dan", ["Frieren"], "dan"),
        ("Frieren, ", ["Frieren"], ""),
        ("Frieren,", ["Frieren"], ""),
    ],
)
def test_the_box_is_split_into_finished_titles_and_the_one_being_typed(text, previous, typed):
    assert split_current(text) == (previous, typed)


def pairs(choices):
    return [(c.name, c.value) for c in choices]


def test_the_text_as_typed_comes_first_then_the_matching_titles():
    found = [("Is It Wrong to Try to Pick Up Girls in a Dungeon?", 2015), ("Danmachi OVA", None)]
    choices = suggestion_choices([], "danmachi", found)
    assert pairs(choices) == [
        ("✏️ Use “danmachi” as typed", "danmachi"),
        (
            "Is It Wrong to Try to Pick Up Girls in a Dungeon? (2015)",
            "Is It Wrong to Try to Pick Up Girls in a Dungeon?",
        ),
        ("Danmachi OVA", "Danmachi OVA"),
    ]


def test_every_choice_keeps_the_titles_already_in_the_box():
    choices = suggestion_choices(["Frieren", "Mushishi"], "one", [("One Piece", 1999)])
    assert [c.value for c in choices] == ["Frieren, Mushishi, one", "Frieren, Mushishi, One Piece"]


def test_a_title_already_in_the_list_or_typed_is_not_suggested_again():
    found = [("frieren", None), ("FRIEREN: Beyond", None), ("Danmachi", None), ("Danmachi", 2015)]
    choices = suggestion_choices(["Frieren"], "danmachi", found)
    assert [c.value for c in choices] == [
        "Frieren, danmachi",  # the typed text; the suggestion "Danmachi" is the same title
        "Frieren, FRIEREN: Beyond",
    ]


def test_a_choice_that_would_not_fit_the_100_characters_is_left_out():
    previous = ["x" * 40, "y" * 40]  # "xxx…, yyy…, " is already 84 characters
    found = [("a" * 16, None), ("b" * 17, None)]  # 84 + 16 = 100 fits, 84 + 17 = 101 does not
    choices = suggestion_choices(previous, "ab", found)
    assert [len(c.value) for c in choices] == [86, 100]
    assert choices[-1].value.endswith("a" * 16)
    # typed text that does not fit is not offered either, while a title that fits still is
    assert [len(c.value) for c in suggestion_choices(previous, "c" * 17, found)] == [100]
    assert suggestion_choices(previous, "c" * 17, [("b" * 17, None)]) == []


def test_a_title_too_long_for_a_button_is_not_suggested():
    long_title = "t" * 81
    choices = suggestion_choices([], "ttt", [(long_title, None), ("t" * 80, None)])
    assert [c.value for c in choices] == ["ttt", "t" * 80]


def test_the_same_title_found_twice_is_suggested_once():
    found = [("Mushishi", 2005), ("MUSHISHI", 2014), ("Other", None)]
    assert [c.value for c in suggestion_choices([], "mus", found)] == ["mus", "Mushishi", "Other"]


def test_typed_text_of_exactly_80_characters_is_offered():
    assert [c.value for c in suggestion_choices([], "z" * 80, [])] == ["z" * 80]


def test_typed_text_too_long_for_a_button_is_not_offered_but_titles_still_are():
    assert [c.value for c in suggestion_choices([], "z" * 81, [("Ok", None)])] == ["Ok"]


def test_nothing_typed_yet_offers_only_titles():
    choices = suggestion_choices(["Frieren"], "", [("Mushishi", None)])
    assert [c.value for c in choices] == ["Frieren, Mushishi"]


def test_at_most_25_choices_and_names_stay_within_discords_limit():
    found = [(f"Title {i}", 2000) for i in range(40)]
    choices = suggestion_choices([], "title", found)
    assert len(choices) == 25
    assert all(len(c.name) <= 100 for c in suggestion_choices([], "q" * 80, [("n" * 80, 2000)]))


class FakeLookup:
    def __init__(self, media):
        self.media = media
        self.asked = []

    async def find_media(self, text):
        self.asked.append(text)
        return self.media


def cog_with_lookup(settings, media):
    cog = VoteCog(make_bot(None, settings))
    lookup = FakeLookup(media)
    cog.bot.get_cog = lambda name: lookup if name == "LookupCog" else None
    return cog, lookup


def show(i, english, romaji=None, year=None):
    return {"id": i, "title": {"english": english, "romaji": romaji}, "seasonYear": year}


async def test_the_shows_box_suggests_titles_for_the_part_after_the_last_comma(settings):
    cog, lookup = cog_with_lookup(
        settings, [show(1, "Frieren", year=2023), show(2, None, "Naruto")]
    )
    choices = await cog.shows_autocomplete(make_interaction(), "Mushishi,  fri")
    assert lookup.asked == ["fri"]
    assert pairs(choices) == [
        ("✏️ Use “fri” as typed", "Mushishi, fri"),
        ("Frieren (2023)", "Mushishi, Frieren"),
        ("Naruto", "Mushishi, Naruto"),
    ]


async def test_a_match_without_an_id_is_ignored(settings):
    cog, _ = cog_with_lookup(settings, [{"title": {"english": "Ghost"}}, show(3, "Real")])
    choices = await cog.shows_autocomplete(make_interaction(), "rea")
    assert [c.value for c in choices] == ["rea", "Real"]


@pytest.mark.parametrize("text", ["", "fr", "Frieren, ", "Frieren, fr", "  "])
async def test_too_little_typed_offers_nothing_and_asks_nobody(settings, text):
    cog, lookup = cog_with_lookup(settings, [show(1, "Frieren")])
    assert await cog.shows_autocomplete(make_interaction(), text) == []
    assert lookup.asked == []


async def test_numbers_are_suggested_from_two_digits_like_in_anime(settings):
    cog, lookup = cog_with_lookup(settings, [show(1, "86 Eighty-Six")])
    choices = await cog.shows_autocomplete(make_interaction(), "86")
    assert lookup.asked == ["86"] and choices[-1].value == "86 Eighty-Six"


async def test_with_five_titles_already_there_nothing_more_is_suggested(settings):
    cog, lookup = cog_with_lookup(settings, [show(1, "Frieren")])
    assert await cog.shows_autocomplete(make_interaction(), "a, b, c, d, e, fri") == []
    assert lookup.asked == []
    four = await cog.shows_autocomplete(make_interaction(), "a, b, c, d, fri")
    assert four[-1].value == "a, b, c, d, Frieren"


async def test_without_the_title_suggester_the_typed_text_is_still_offered(settings):
    cog = VoteCog(make_bot(None, settings))
    choices = await cog.shows_autocomplete(make_interaction(), "Mushishi, danmachi")
    assert [c.value for c in choices] == ["Mushishi, danmachi"]


async def test_a_picked_suggestion_is_a_list_the_command_accepts(settings):
    cog, _ = cog_with_lookup(settings, [show(1, "Frieren")])
    choices = await cog.shows_autocomplete(make_interaction(), "Mushishi, fri")
    for choice in choices:
        assert (
            parse_options(choice.value)[0] == "Mushishi" and len(parse_options(choice.value)) == 2
        )


async def test_it_works_with_the_real_title_list_of_anime(settings):
    catalog = catalog_with(("Sousou no Frieren", "Frieren: Beyond Journey's End"), ("Naruto", None))
    client, _, _ = make_client(lambda q, v: {"Page": {"media": []}})
    bot = make_bot(client, settings, catalog)
    lookup = LookupCog(bot)
    bot.get_cog = lambda name: lookup if name == "LookupCog" else None
    cog = VoteCog(bot)
    choices = await cog.shows_autocomplete(make_interaction(), "Mushishi, friere")
    assert pairs(choices) == [
        ("✏️ Use “friere” as typed", "Mushishi, friere"),
        ("Frieren: Beyond Journey's End (2020)", "Mushishi, Frieren: Beyond Journey's End"),
    ]


def test_the_shows_box_has_suggestions_attached():
    assert VoteCog.vote.autocomplete is not None
    assert "shows" in VoteCog.vote._params
    assert VoteCog.vote._params["shows"].autocomplete is not None

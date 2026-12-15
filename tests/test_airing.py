from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from kagari.cogs.airing import (
    CARDS_PER_PAGE,
    AiringCog,
    AiringView,
    airing_window,
    build_card,
    page_count,
    pick_entries,
)
from tests.conftest import make_bot, make_client, make_interaction, make_media

MANILA = ZoneInfo("Asia/Manila")


def entry(at, popularity, title="Show", episode=1, id=1, url=True):
    media = make_media(id, popularity=popularity, title={"english": title, "romaji": title})
    if not url:
        media["siteUrl"] = None
    return {"airingAt": at, "episode": episode, "media": media}


def test_today_and_tomorrow_windows_use_local_midnight():
    now = datetime(2026, 11, 11, 20, 43, tzinfo=MANILA)
    midnight = datetime(2026, 11, 11, tzinfo=MANILA)
    assert airing_window("today", now, MANILA) == (
        int(midnight.timestamp()),
        int((midnight + timedelta(days=1)).timestamp()),
    )
    assert airing_window("tomorrow", now, MANILA) == (
        int((midnight + timedelta(days=1)).timestamp()),
        int((midnight + timedelta(days=2)).timestamp()),
    )


def test_today_depends_on_the_configured_timezone_not_utc():
    # 18:30 UTC on Nov 11 is already Nov 12 in Manila.
    now = datetime(2026, 11, 11, 18, 30, tzinfo=timezone.utc)
    start, _ = airing_window("today", now, MANILA)
    assert start == int(datetime(2026, 11, 12, tzinfo=MANILA).timestamp())


def test_week_window_is_a_stable_ten_minute_bucket_lasting_seven_days():
    now = datetime(2026, 11, 11, 20, 43, 27, tzinfo=MANILA)
    start, end = airing_window("week", now, MANILA)
    assert start % 600 == 0
    assert 0 <= int(now.timestamp()) - start < 600
    assert end - start == 7 * 86400
    # Three minutes later is the same bucket, so the AniList query is identical (and cacheable);
    # ten minutes later is the next bucket.
    assert airing_window("week", now + timedelta(minutes=3), MANILA) == (start, end)
    assert airing_window("week", now + timedelta(minutes=10), MANILA)[0] == start + 600


def test_day_length_is_correct_across_a_clock_change():
    new_york = ZoneInfo("America/New_York")
    now = datetime(2026, 3, 8, 12, 0, tzinfo=new_york)  # the day the clocks spring forward
    start, end = airing_window("today", now, new_york)
    assert end - start == 23 * 3600


def test_pick_entries_keeps_most_popular_then_sorts_by_time():
    entries = [entry(300, 10), entry(100, 50), entry(200, 5), entry(400, 40)]
    picked = pick_entries(entries, 2)
    assert [e["airingAt"] for e in picked] == [100, 400]


def test_card_shows_cover_episode_time_score_and_genres():
    card = build_card(entry(1_800_000_000, 1, title="Frieren", episode=7), with_date=False)
    assert card.title == "Frieren"
    assert card.url == "https://anilist.co/anime/1"
    assert card.thumbnail.url == "https://img.example/cover.jpg"
    assert card.color.value == 0xE4A15D
    assert "<t:1800000000:t> · <t:1800000000:R>" in card.description
    assert "Episode **7** of 28 · TV" in card.description
    assert "9.1/10" in card.description
    assert "Adventure, Drama, Fantasy" in card.description


def test_card_shows_the_date_for_the_week_view():
    card = build_card(entry(1_800_000_000, 1), with_date=True)
    assert "<t:1800000000:f>" in card.description
    assert "<t:1800000000:t>" not in card.description


def test_card_copes_with_missing_data():
    bare = {"airingAt": 100, "episode": None, "media": {"id": 9, "title": {"romaji": "Bare"}}}
    card = build_card(bare, with_date=False)
    assert card.title == "Bare"
    assert card.url is None
    assert card.thumbnail.url is None
    assert "Episode **?**" in card.description
    assert "⭐" not in card.description


def test_page_count():
    assert [page_count(n) for n in (0, 1, 5, 6, 10, 11)] == [1, 1, 1, 2, 2, 3]


def make_view(count, owner_id=42, **kwargs):
    entries = [entry(1000 + i, i, title=f"Show {i}", id=i + 1) for i in range(count)]
    defaults = dict(
        label="today (Mon, Nov 16)",
        found=count,
        truncated=False,
        tz_name="Asia/Tokyo",
        with_date=False,
    )
    defaults.update(kwargs)
    return AiringView(owner_id, entries, **defaults)


async def test_view_pages_through_the_cards_and_updates_the_buttons():
    view = make_view(12)
    assert view.pages == 3
    assert len(view.embeds()) == CARDS_PER_PAGE
    assert view.previous_page.disabled and not view.next_page.disabled
    assert view.indicator.label == "1 / 3"
    assert "page 1/3" in view.content()

    interaction = make_interaction()
    await view.next_page.callback(interaction)
    await view.next_page.callback(interaction)
    last = interaction.response.edit_message.call_args.kwargs
    assert [c.title for c in last["embeds"]] == ["Show 10", "Show 11"]
    assert view.next_page.disabled and not view.previous_page.disabled
    assert view.indicator.label == "3 / 3"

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


async def test_message_text_notes_what_was_left_out():
    text = make_view(3, found=40, truncated=True).content()
    assert "Showing the 3 most popular of 40 episodes" in text
    assert "cut off" in text
    assert "Japanese broadcast times" in text
    assert "Asia/Tokyo" in text


async def test_a_full_page_of_huge_cards_stays_under_discord_limits():
    long = {"english": "Long Title " * 40, "romaji": "R"}
    entries = [
        {
            "airingAt": 1000 + i,
            "episode": 1,
            "media": make_media(i + 1, title=long, genres=["Genre" * 30] * 20),
        }
        for i in range(30)
    ]
    view = AiringView(
        1, entries, label="in the next 7 days", found=300, truncated=True, tz_name="Asia/Tokyo",
        with_date=True,
    )  # fmt: skip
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


async def test_command_queries_the_right_window_and_replies(settings):
    seen = {}

    def handler(query, variables):
        seen.update(variables)
        return {
            "Page": {
                "pageInfo": {"hasNextPage": False},
                "airingSchedules": [entry(1_800_000_000, 100, title="Frieren")],
            }
        }

    client, _, _ = make_client(handler)
    cog = AiringCog(make_bot(client, settings))
    cog._now = lambda: datetime(2026, 11, 11, 20, 43, tzinfo=MANILA)
    interaction = make_interaction()

    await cog.airing.callback(cog, interaction, "tomorrow")

    midnight = datetime(2026, 11, 12, tzinfo=MANILA)
    assert seen["start"] == int(midnight.timestamp()) - 1  # AniList's bounds are exclusive
    assert seen["end"] == int((midnight + timedelta(days=1)).timestamp())
    sent = interaction.followup.send.call_args.kwargs
    assert "tomorrow (Thu, Nov 12)" in sent["content"]
    assert [card.title for card in sent["embeds"]] == ["Frieren"]
    assert "view" not in sent  # one page: no buttons


async def test_unknown_day_value_falls_back_to_today(settings):
    client, session, _ = make_client(
        lambda q, v: {"Page": {"pageInfo": {"hasNextPage": False}, "airingSchedules": []}}
    )
    cog = AiringCog(make_bot(client, settings))
    cog._now = lambda: datetime(2026, 11, 11, 20, 43, tzinfo=MANILA)
    interaction = make_interaction()
    await cog.airing.callback(cog, interaction, "yesterday")
    assert "Nothing found" in interaction.followup.send.call_args.args[0]
    assert "today" in interaction.followup.send.call_args.args[0]


async def test_many_episodes_come_with_buttons(settings):
    airing = [entry(1000 + i, i, title=f"Show {i}", id=i + 1) for i in range(12)]
    client, _, _ = make_client(
        lambda q, v: {"Page": {"pageInfo": {"hasNextPage": False}, "airingSchedules": airing}}
    )
    cog = AiringCog(make_bot(client, settings))
    cog._now = lambda: datetime(2026, 11, 11, 20, 43, tzinfo=MANILA)
    interaction = make_interaction()

    await cog.airing.callback(cog, interaction, "today")

    sent = interaction.followup.send.call_args.kwargs
    assert isinstance(sent["view"], AiringView)
    assert len(sent["embeds"]) == CARDS_PER_PAGE
    assert sent["view"].message is interaction.followup.send.return_value


async def test_repeated_week_requests_share_one_cached_answer(settings):
    client, session, _ = make_client(
        lambda q, v: {"Page": {"pageInfo": {"hasNextPage": False}, "airingSchedules": []}}
    )
    cog = AiringCog(make_bot(client, settings))
    moments = iter(
        [
            datetime(2026, 11, 11, 20, 43, 10, tzinfo=MANILA),
            datetime(2026, 11, 11, 20, 46, 50, tzinfo=MANILA),
        ]
    )
    cog._now = lambda: next(moments)
    await cog.airing.callback(cog, make_interaction(), "week")
    await cog.airing.callback(cog, make_interaction(), "week")
    assert len(session.calls) == 1

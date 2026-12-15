import pytest

from kagari import check
from kagari.check import CheckResult, check_suggestions
from tests.conftest import FakeResponse, make_client


async def test_reports_the_titles_and_time_when_anilist_answers():
    media = [{"id": 1, "title": {"romaji": "Sousou no Frieren", "english": "Frieren"}}]
    client, _, _ = make_client(lambda q, v: {"Page": {"media": media}})
    result = await check_suggestions(client, "fri")
    assert result.ok and result.titles == ["Frieren"]
    assert "1 titles in" in result.summary()


async def test_reports_zero_titles_as_a_finding_not_a_failure():
    client, _, _ = make_client(lambda q, v: {"Page": {"media": []}})
    result = await check_suggestions(client, "fri")
    assert result.ok and result.titles == []
    assert "found no titles" in result.summary()


async def test_reports_why_it_failed():
    client, _, _ = make_client(lambda q, v: FakeResponse(503, {}))
    result = await check_suggestions(client, "fri")
    assert not result.ok
    assert "AniListUnavailable" in result.summary() and "503" in result.summary()


def test_slow_means_too_slow_for_discord():
    assert CheckResult(True, 2.6, ["x"]).slow
    assert not CheckResult(True, 0.4, ["x"]).slow


def test_the_command_prints_a_verdict(monkeypatch, capsys):
    async def fake(client, text, clock=None):
        return CheckResult(True, 0.3, ["Frieren"])

    monkeypatch.setattr(check, "check_suggestions", fake)

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(check.aiohttp, "ClientSession", FakeSession)
    assert check.main(["fri"]) == 0
    out = capsys.readouterr().out
    assert "'fri'" in out and "Frieren" in out and "RESULT: OK" in out


@pytest.mark.parametrize(
    ("result", "code", "words"),
    [
        (CheckResult(False, 1.0, error="nope"), 1, "could not be reached"),
        (CheckResult(True, 0.2, []), 1, "no titles"),
        (CheckResult(True, 3.1, ["x"]), 0, "took 3.1s"),
    ],
)
def test_the_command_explains_each_outcome(monkeypatch, capsys, result, code, words):
    async def fake(client, text, clock=None):
        return result

    monkeypatch.setattr(check, "check_suggestions", fake)

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(check.aiohttp, "ClientSession", FakeSession)
    assert check.main(["fri"]) == code
    assert words in capsys.readouterr().out


def test_the_command_asks_for_frieren_when_no_text_is_given(monkeypatch, capsys):
    # AniList's search only matches whole words, so a half word like "fri" finds nothing.
    seen = []

    async def fake(client, text, clock=None):
        seen.append(text)
        return CheckResult(True, 0.3, ["Frieren"])

    monkeypatch.setattr(check, "check_suggestions", fake)

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(check.aiohttp, "ClientSession", FakeSession)
    assert check.main([]) == 0
    assert seen == ["frieren", "frieren"]

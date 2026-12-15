"""Start-up: a missing or rejected token ends the program with one clear line, not a traceback."""

import discord
import pytest

from kagari import __main__ as entry

SECRET = "MTIzNDU2.secret-token-value"


def _clean_env(monkeypatch, token):
    monkeypatch.setattr(entry, "load_dotenv", lambda: None)  # never read a real .env
    for name in ("DISCORD_TOKEN", "GUILD_ID", "TIMEZONE", "LOG_LEVEL"):
        monkeypatch.delenv(name, raising=False)
    if token is not None:
        monkeypatch.setenv("DISCORD_TOKEN", token)


@pytest.mark.parametrize("token", [None, "", "   ", "your-discord-bot-token"])
def test_missing_token_prints_one_line_and_exits(monkeypatch, capsys, token):
    _clean_env(monkeypatch, token)
    with pytest.raises(SystemExit) as stop:
        entry.main()
    assert stop.value.code == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1
    assert err[0].startswith("Configuration error: DISCORD_TOKEN is not set")


def test_rejected_token_prints_one_line_without_the_token(monkeypatch, capsys):
    _clean_env(monkeypatch, SECRET)

    def rejected(self, token, **kwargs):
        raise discord.LoginFailure("Improper token has been passed.")

    monkeypatch.setattr(entry.KagariBot, "run", rejected)
    with pytest.raises(SystemExit) as stop:
        entry.main()
    assert stop.value.code == 1
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1
    assert err[0].startswith("Login failed")
    assert "Improper token" in err[0]
    assert SECRET not in err[0]

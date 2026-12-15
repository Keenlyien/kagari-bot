import pytest

from kagari.config import ConfigError, load_settings


def env(**overrides):
    base = {"DISCORD_TOKEN": "abc.def.ghi"}
    base.update(overrides)
    return base


def test_defaults():
    s = load_settings(env())
    assert s.token == "abc.def.ghi"
    assert s.guild_id is None
    assert str(s.timezone) == "Asia/Tokyo"
    assert s.anilist_max_per_minute == 25
    assert s.log_level == "INFO"


def test_all_values():
    s = load_settings(
        env(GUILD_ID="123456789", TIMEZONE="UTC", ANILIST_MAX_PER_MINUTE="10", LOG_LEVEL="debug")
    )
    assert s.guild_id == 123456789
    assert str(s.timezone) == "UTC"
    assert s.anilist_max_per_minute == 10
    assert s.log_level == "DEBUG"


def test_empty_guild_id_means_global():
    assert load_settings(env(GUILD_ID="  ")).guild_id is None


@pytest.mark.parametrize("token", [None, "", "   ", "your-discord-bot-token"])
def test_missing_or_placeholder_token(token):
    values = {} if token is None else {"DISCORD_TOKEN": token}
    with pytest.raises(ConfigError, match="DISCORD_TOKEN"):
        load_settings(values)


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"GUILD_ID": "my-server"}, "GUILD_ID"),
        ({"GUILD_ID": "²³"}, "GUILD_ID"),  # looks like digits to str.isdigit() but is not a number
        ({"TIMEZONE": "Mars/Olympus"}, "TIMEZONE"),
        ({"TIMEZONE": "../etc/passwd"}, "TIMEZONE"),
        ({"ANILIST_MAX_PER_MINUTE": "lots"}, "ANILIST_MAX_PER_MINUTE"),
        ({"ANILIST_MAX_PER_MINUTE": "0"}, "ANILIST_MAX_PER_MINUTE"),
        ({"ANILIST_MAX_PER_MINUTE": "91"}, "ANILIST_MAX_PER_MINUTE"),
        ({"LOG_LEVEL": "LOUD"}, "LOG_LEVEL"),
        ({"LOG_LEVEL": "NOTSET"}, "LOG_LEVEL"),
    ],
)
def test_invalid_values_give_clear_errors(overrides, message):
    with pytest.raises(ConfigError, match=message):
        load_settings(env(**overrides))


def test_data_dir_defaults_to_a_data_folder_next_to_the_package():
    from kagari.config import DEFAULT_DATA_DIR

    settings = load_settings({"DISCORD_TOKEN": "tok"})
    assert settings.data_dir == DEFAULT_DATA_DIR
    assert DEFAULT_DATA_DIR.name == "data" and (DEFAULT_DATA_DIR.parent / "kagari").is_dir()


def test_data_dir_can_be_changed(tmp_path):
    settings = load_settings({"DISCORD_TOKEN": "tok", "DATA_DIR": f"  {tmp_path} "})
    assert settings.data_dir == tmp_path

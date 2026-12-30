"""The settings helpers of the live Discord check (integration/), which itself runs only in
.github/workflows/integration.yml."""

import base64
from pathlib import Path

import pytest

from discord_codex_bot.config import load_config
from integration.live import (
    CHANNEL,
    GUILD,
    TOKEN,
    LiveSettings,
    application_id,
    bot_env,
    run_marker,
    settings_from_env,
)

BOT_ID = "123456789012345678"
GUILD_ID = "111111111111111111"
CHANNEL_ID = "222222222222222222"


def _token(user_id: str = BOT_ID) -> str:
    head = base64.urlsafe_b64encode(user_id.encode()).decode().rstrip("=")
    return f"{head}.AAAAAA.not-a-real-secret"


def _env(**extra: str) -> dict[str, str]:
    return {TOKEN: _token(), GUILD: GUILD_ID, CHANNEL: CHANNEL_ID, **extra}


def test_no_settings_means_skip() -> None:
    assert settings_from_env({}) is None
    assert settings_from_env({TOKEN: " ", GUILD: "", CHANNEL: ""}) is None


def test_reads_all_three() -> None:
    settings = settings_from_env(_env())
    assert settings == LiveSettings(_token(), int(GUILD_ID), int(CHANNEL_ID))


def test_partial_or_malformed_settings_fail_instead_of_skipping() -> None:
    with pytest.raises(ValueError, match=CHANNEL):
        settings_from_env({TOKEN: _token(), GUILD: GUILD_ID})
    with pytest.raises(ValueError, match=GUILD):
        settings_from_env(_env(**{GUILD: "general"}))


def test_token_stays_out_of_repr_and_errors() -> None:
    token = _token()
    assert token not in repr(settings_from_env(_env()))
    with pytest.raises(ValueError) as error:
        settings_from_env({TOKEN: token, GUILD: "x", CHANNEL: CHANNEL_ID})
    assert token not in str(error.value)


def test_application_id_from_token() -> None:
    assert application_id(_token()) == int(BOT_ID)
    # base64 of a 19-digit ID needs padding restored; '-'/'_' are the URL-safe alphabet.
    assert application_id(_token("1234567890123456789")) == 1234567890123456789
    for bad in ("", "not base64!.x.y", _token("hello-world-text")):
        with pytest.raises(ValueError, match=TOKEN):
            application_id(bad)


def test_bot_env_loads_as_a_config_scoped_to_the_test_server(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parent.parent
    config = load_config(bot_env(settings_from_env(_env()), tmp_path, repo))
    assert config.discord_token == _token()
    assert config.application_id == int(BOT_ID)
    assert config.allowed_guild_ids == {int(GUILD_ID)}
    assert config.allowed_channel_ids == {int(CHANNEL_ID)}
    assert config.codex_home == tmp_path / "codex"
    assert config.routing_path.is_file() and config.apis_path.is_file()
    assert config.search_url == "" and config.sandbox_url == ""


def test_run_marker() -> None:
    assert run_marker({"GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "2"}) == "dcb-integration 42.2"
    assert run_marker({}).startswith("dcb-integration local-")

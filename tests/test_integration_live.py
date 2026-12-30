"""The settings helpers of the live Discord check (integration/), which itself runs only in
.github/workflows/integration.yml."""

import base64
import contextlib
import re
import types
from dataclasses import replace
from pathlib import Path

import discord
import pytest

from discord_codex_bot.bot import DiscordCodexClient
from discord_codex_bot.codex import CodexResult
from discord_codex_bot.config import Config, load_config
from integration.live import (
    CHANNEL,
    GUILD,
    OPTIONAL,
    REQUIRED,
    TOKEN,
    LiveSettings,
    application_id,
    bot_env,
    describe,
    permission_gaps,
    permission_value,
    run_marker,
    settings_from_env,
)
from integration.test_discord_live import AsMember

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


def test_permission_table_matches_the_readme_invite() -> None:
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    assert str(permission_value(REQUIRED)) in readme
    assert str(permission_value(REQUIRED + OPTIONAL)) in readme
    # Every invite URL grants at least what the Bot needs.
    invites = [int(value) for value in re.findall(r"[?&]permissions=(\d+)", readme)]
    assert invites
    for value in invites:
        assert permission_gaps(discord.Permissions(value))[0] == [], value
    for need in REQUIRED + OPTIONAL:
        assert hasattr(discord.Permissions, need.flag), need.flag
        assert need.label in readme, need.label


def test_permission_gaps_name_what_is_missing() -> None:
    granted = discord.Permissions(view_channel=True, send_messages=True, manage_threads=True)
    missing, optional = permission_gaps(granted)
    assert [need.flag for need in missing] == [
        "send_messages_in_threads",
        "read_message_history",
        "attach_files",
        "embed_links",
    ]
    assert [need.flag for need in optional] == ["manage_messages"]
    assert describe(optional).startswith("Manage Messages (link cleaning")
    assert permission_gaps(discord.Permissions(permission_value(REQUIRED + OPTIONAL))) == ([], [])


async def test_as_member_drives_the_mention_pipeline_offline(config: Config, tmp_path) -> None:
    """Simulated, not live: the same wrapper the live test uses takes a bot-authored message
    past on_message's bot check, and the Bot's own code then runs to delivery. Discord's side
    is a recorder here."""
    client = DiscordCodexClient(
        replace(config, codex_home=tmp_path / "codex", permanent_memory_dir=tmp_path / "perm")
    )
    me = types.SimpleNamespace(id=123, bot=True, display_name="test bot")
    client._connection.user = me
    log: list[tuple] = []

    class Channel:
        id = next(iter(config.allowed_channel_ids))
        parent_id = None

        @contextlib.asynccontextmanager
        async def typing(self):
            log.append(("typing",))
            yield

        async def send(self, text, **kwargs):
            log.append(("send", text))

    class Placeholder:
        async def edit(self, **kwargs):
            log.append(("edit", kwargs["content"], "attachments" in kwargs))
            return types.SimpleNamespace(id=7)

    async def reply(text, **kwargs):
        log.append(("reply", text, kwargs["mention_author"]))
        return Placeholder()

    message = types.SimpleNamespace(
        id=5,
        content="<@123> 問題",
        author=types.SimpleNamespace(id=123, bot=True, display_name="test bot"),
        mentions=[me],
        channel=Channel(),
        guild=types.SimpleNamespace(id=next(iter(config.allowed_guild_ids))),
        reference=None,
        attachments=[],
        stickers=[],
        embeds=[],
        thread=None,
        reply=reply,
    )

    async def answer(prompt, attachments, guild_id, user_id, **kwargs) -> CodexResult:
        log.append(("answer", prompt, user_id))
        return CodexResult(text="答" * 2500)

    client._answer = answer
    await client.on_message(message)
    assert log == []  # as Discord delivers it: a bot's message is ignored
    wrapped = AsMember(message)
    assert wrapped.author.bot is False and wrapped.author == me and wrapped.id == 5
    await client.on_message(wrapped)
    assert [entry[0] for entry in log] == ["typing", "reply", "answer", "edit", "send"]
    assert log[2] == ("answer", "問題", 123)
    assert log[1][2] is False  # the placeholder replies without pinging
    assert log[3] == ("edit", "答" * 2000, True)
    assert log[4] == ("send", "答" * 500)

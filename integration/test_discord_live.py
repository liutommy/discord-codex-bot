"""Starts the Bot itself with a test bot's token against a real Discord test server.

The Bot ignores other bots' messages, and Discord does not let a bot run another bot's slash
commands, so this does not play a member. It checks what only a real server can show: the Bot
logs in, registers its slash commands in the test guild, and an answer it posts (format_reply,
split_discord_message, the client's default allowed_mentions) reads back from the API as sent,
split under Discord's limit and pinging no one."""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path

import discord
import pytest

from discord_codex_bot import bot as bot_module
from discord_codex_bot.bot import DiscordCodexClient
from discord_codex_bot.config import load_config
from discord_codex_bot.output import DISCORD_MESSAGE_LIMIT, format_reply, split_discord_message
from integration.live import NAMES, REQUIRE, LiveSettings, bot_env, run_marker, settings_from_env

REPO = Path(__file__).resolve().parent.parent
READY_SECONDS = 90
STEP_SECONDS = 30


@pytest.fixture
def live() -> LiveSettings:
    settings = settings_from_env(os.environ)
    if settings is None:
        if os.environ.get(REQUIRE) == "1":
            pytest.fail(f"{REQUIRE}=1 but none of {', '.join(NAMES)} is set")
        pytest.skip(f"no live Discord settings ({', '.join(NAMES)})")
    return settings


async def _start(client: DiscordCodexClient, token: str) -> asyncio.Task:
    """Runs the client until it is ready; a failed login ends the task instead, and its error
    (never the token) fails the test."""
    runner = asyncio.create_task(client.start(token))
    ready = asyncio.create_task(client.wait_until_ready())
    done, _ = await asyncio.wait(
        {runner, ready}, timeout=READY_SECONDS, return_when="FIRST_COMPLETED"
    )
    if runner in done:
        ready.cancel()
        runner.result()  # raises LoginFailure, PrivilegedIntentsRequired, ...
        pytest.fail("the client stopped before it was ready")
    if ready not in done:
        ready.cancel()
        runner.cancel()
        pytest.fail(f"the Bot was not ready within {READY_SECONDS} s")
    return runner


async def test_bot_logs_in_registers_commands_and_posts(
    live: LiveSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(bot_env(live, tmp_path, REPO))

    # The runner has no Codex CLI: report a good login so on_ready and the login watch neither
    # crash nor take it as a lost login.
    async def logged_in(_config) -> str:
        return "整合測試：不檢查 Codex 登入（視為有效）"

    monkeypatch.setattr(bot_module, "codex_login_status", logged_in)
    client = DiscordCodexClient(config)
    # Operator alerts DM the test bot's owner; a test run must not.
    alerts: list[str] = []

    async def no_dm(kind: str, text: str, cooldown: bool = True) -> None:
        alerts.append(kind)

    monkeypatch.setattr(client.alerts, "_send", no_dm)

    runner = await _start(client, live.token)
    sent: list[discord.Message] = []
    channel = None
    try:
        assert client.get_guild(live.guild_id) is not None, "the test bot is not in the test guild"

        # setup_hook copied the commands to the guild and synced them; a failed sync is only
        # logged there, so compare what Discord now holds with the Bot's own tree.
        guild = discord.Object(id=live.guild_id)
        expected = {command.name for command in client.tree.get_commands(guild=guild)}
        async with asyncio.timeout(STEP_SECONDS):
            registered = {command.name for command in await client.tree.fetch_commands(guild=guild)}
        assert expected, "the Bot's command tree is empty"
        assert registered == expected

        async with asyncio.timeout(STEP_SECONDS):
            channel = client.get_channel(live.channel_id) or await client.fetch_channel(
                live.channel_id
            )
        assert getattr(getattr(channel, "guild", None), "id", None) == live.guild_id

        # An answer longer than one message, quoting @everyone as a model answer might.
        marker = run_marker(os.environ)
        line = (
            "整合測試的回答會被切成多則訊息，每則都在 Discord 的長度上限內。@everyone 不該被提及。"
        )
        answer = "\n".join(f"{marker} 第 {n} 行：{line}" for n in range(1, 41))
        chunks = split_discord_message(format_reply(f"{marker}：Bot 能正常發訊息嗎？", answer))
        assert len(chunks) > 1
        async with asyncio.timeout(STEP_SECONDS * len(chunks)):
            for chunk in chunks:
                sent.append(await channel.send(chunk))  # the client's default allowed_mentions

        async with asyncio.timeout(STEP_SECONDS * len(chunks)):
            for message, chunk in zip(sent, chunks, strict=True):
                fetched = await channel.fetch_message(message.id)
                assert fetched.author.id == client.user.id
                assert len(fetched.content) <= DISCORD_MESSAGE_LIMIT
                assert fetched.content == chunk
                assert not fetched.mention_everyone
                assert not fetched.mentions and not fetched.role_mentions
        assert alerts == []
    finally:
        for message in sent:
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
        await client.close()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(runner, STEP_SECONDS)

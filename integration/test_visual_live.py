"""The visual check's round trip through real Discord: the Bot posts every scenario in the test
channel through its own send paths, each message is read back from Discord's API, and the
read-back is drawn and diffed against the same baselines the offline check uses.

A zero diff shows that what Discord stores for the Bot's messages (content and buttons) draws
the same as what the Bot meant to send. It does not show how Discord's own client draws them:
that client cannot be driven or screenshotted without automating a user account, which
Discord's terms forbid. The scenario messages carry no run marker, since a marker would change
the picture; they are deleted when the test ends, pass or fail."""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
from pathlib import Path

import discord
import pytest

from discord_codex_bot import bot as bot_module
from discord_codex_bot.bot import DiscordCodexClient
from discord_codex_bot.config import load_config
from integration.live import NAMES, REQUIRE, LiveSettings, bot_env, settings_from_env
from integration.test_discord_live import REPO, _start
from integration.visual.check import check, environment_problems, report
from integration.visual.render import Renderer
from integration.visual.scenarios import drive, from_api

# Set by .github/workflows/visual.yml: `pytest integration` in the integration workflow must not
# run this on every PR, so without it the test skips even when the secrets are there.
GATE = "RUN_VISUAL_LIVE"
OUT = Path(os.environ.get("VISUAL_OUT", Path(tempfile.gettempdir()) / "dcb-visual-live"))


@pytest.fixture
def live_settings() -> LiveSettings:
    if os.environ.get(GATE) != "1":
        pytest.skip(f"the visual round trip runs only with {GATE}=1 (visual.yml)")
    settings = settings_from_env(os.environ)
    if settings is None:
        if os.environ.get(REQUIRE) == "1":
            pytest.fail(f"{REQUIRE}=1 but none of {', '.join(NAMES)} is set")
        pytest.skip(f"no live Discord settings ({', '.join(NAMES)})")
    return settings


class LiveDestination:
    def __init__(self, channel, sent: list[discord.Message]) -> None:
        self.channel = channel
        self.sent = sent
        self.mine: list[discord.Message] = []

    async def send(self, content=None, *, files=None, view=None, **_ignored):
        kwargs = {"view": view} if view is not None else {}
        message = await self.channel.send(content, files=files or None, **kwargs)
        self.sent.append(message)
        self.mine.append(message)
        return message


class LiveSink:
    """Sends to the test channel and reads every message back from the API."""

    def __init__(self, client: DiscordCodexClient, channel) -> None:
        self.client = client
        self.channel = channel
        self.sent: list[discord.Message] = []
        self._placeholder: discord.Message | None = None

    async def _read(self, message: discord.Message) -> dict:
        return from_api(await self.client.http.get_message(self.channel.id, message.id))

    def destination(self) -> LiveDestination:
        return LiveDestination(self.channel, self.sent)

    async def messages(self, destination: LiveDestination) -> list[dict]:
        return [await self._read(message) for message in destination.mine]

    async def show(self, text: str, view) -> None:
        if self._placeholder is None:
            kwargs = {"view": view} if view is not None else {}
            self._placeholder = await self.channel.send(text, **kwargs)
            self.sent.append(self._placeholder)
        else:
            self._placeholder = await self._placeholder.edit(content=text, view=view)

    async def placeholder(self) -> dict:
        assert self._placeholder is not None
        return await self._read(self._placeholder)


async def test_posted_messages_draw_like_the_baselines(
    live_settings: LiveSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(bot_env(live_settings, tmp_path / "state", REPO))

    async def logged_in(_config) -> str:
        return "整合測試：不檢查 Codex 登入（視為有效）"

    monkeypatch.setattr(bot_module, "codex_login_status", logged_in)
    client = DiscordCodexClient(config)

    async def no_dm(kind: str, text: str, cooldown: bool = True) -> None:
        pass

    monkeypatch.setattr(client.alerts, "_send", no_dm)
    runner = await _start(client, live_settings.token)
    sink = None
    try:
        channel = client.get_channel(live_settings.channel_id) or await client.fetch_channel(
            live_settings.channel_id
        )
        sink = LiveSink(client, channel)
        scenarios = await drive(client, sink, guild_id=live_settings.guild_id)
        async with Renderer(tmp_path / "render") as renderer:
            problems = environment_problems(renderer.environment())
            results = await check(scenarios, renderer, OUT)
        summary = report(results, problems)
        print(summary)
        assert not problems and all(result.ok for result in results), summary
    finally:
        for message in sink.sent if sink else ():
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
        await client.close()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(runner, 30)

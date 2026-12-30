"""Starts the Bot itself with a test bot's token against a real Discord test server, and runs
its Discord-facing features there.

What can and cannot be live:
- The Bot ignores messages from bots, Discord does not let a bot run another bot's slash
  commands or press its buttons, and driving a user account breaks Discord's terms. So nothing
  here is a member's real input.
- Live, with real Discord I/O: login and intents, the permission preflight, the slash command
  registration, the @mention pipeline, link cleaning, reminder and wish notice delivery, history
  reads and the emoji list. The handlers that a member's message starts (the @mention pipeline,
  link cleaning) are entered with a message the test bot posted, shown to the handler as a
  member's (`AsMember`); everything after that is the Bot's own code talking to Discord.
- Stubbed: the model answer (`_answer`), which would spend a backend's quota, and the Codex
  login check, which needs the Codex CLI.
- Not live: slash commands, buttons, modals and reactions as a member uses them. Their handlers
  are covered by the offline tests in tests/ (see the PR that added this file for the list).

Everything is posted in the test channel and every message the test bot posted there during
the run is deleted at the end, pass or fail."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import time
import warnings
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import discord
import pytest
import pytest_asyncio

from discord_codex_bot import bot as bot_module
from discord_codex_bot import channel_history
from discord_codex_bot.bot import DiscordCodexClient
from discord_codex_bot.codex import CodexResult
from discord_codex_bot.config import load_config
from discord_codex_bot.output import DISCORD_MESSAGE_LIMIT, split_discord_message
from discord_codex_bot.summary import recent_messages
from discord_codex_bot.ui import AnswerButton, spoken
from discord_codex_bot.wishes import Wish, WishNotice
from integration.live import (
    NAMES,
    REQUIRE,
    LiveSettings,
    bot_env,
    describe,
    permission_gaps,
    run_marker,
    settings_from_env,
)

REPO = Path(__file__).resolve().parent.parent
READY_SECONDS = 90
STEP_SECONDS = 30
# A 1x1 PNG: an answer's image, so the reply carries a real attachment.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYPhfDwAChwGA60e6kg"
    "AAAABJRU5ErkJggg=="
)

pytestmark = pytest.mark.asyncio(loop_scope="module")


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


class _MemberAuthor:
    """The test bot as an author, with `bot` off."""

    bot = False

    def __init__(self, author: discord.abc.User) -> None:
        self._author = author

    def __getattr__(self, name: str):
        return getattr(self._author, name)

    def __eq__(self, other: object) -> bool:
        return getattr(other, "id", None) == self._author.id

    def __hash__(self) -> int:
        return hash(self._author.id)


class AsMember:
    """A message the test bot posted, as the Bot's handlers would see a member's. Discord
    delivers it with author.bot set, which every member-facing handler returns on; this changes
    that one fact and forwards everything else (reply, delete, channel, guild, mentions) to the
    real message."""

    def __init__(self, message: discord.Message) -> None:
        self._message = message
        self.author = _MemberAuthor(message.author)

    def __getattr__(self, name: str):
        return getattr(self._message, name)


@dataclass
class Live:
    client: DiscordCodexClient
    settings: LiveSettings
    channel: discord.TextChannel
    marker: str
    # Alerts the Bot tried to DM its owner, by kind; held back, and the last test fails on any.
    alerts: list[str]

    @property
    def me(self) -> int:
        assert self.client.user is not None
        return self.client.user.id

    async def post(self, text: str, **kwargs) -> discord.Message:
        async with asyncio.timeout(STEP_SECONDS):
            return await self.channel.send(text, **kwargs)

    async def after(self, message: discord.Message) -> list[discord.Message]:
        """The test bot's messages after `message`, oldest first, as Discord stores them."""
        async with asyncio.timeout(STEP_SECONDS):
            return [
                m
                async for m in self.channel.history(after=message, limit=50, oldest_first=True)
                if m.author.id == self.me
            ]

    async def fetch(self, message_id: int) -> discord.Message | None:
        async with asyncio.timeout(STEP_SECONDS):
            try:
                return await self.channel.fetch_message(message_id)
            except discord.NotFound:
                return None


# Where the run notes its preflight and cleanup results; integration.yml prints it to the log
# and the run's summary page after pytest, pass or fail.
REPORT = "DISCORD_LIVE_REPORT"


def _summary(line: str) -> None:
    path = os.environ.get(REPORT)
    if path:
        with open(path, "a", encoding="utf-8") as report:
            report.write(line + "\n")


async def _ours_since(client: DiscordCodexClient, channel, started: int) -> list[discord.Message]:
    async with asyncio.timeout(STEP_SECONDS * 4):
        return [
            message
            async for message in channel.history(after=discord.Object(id=started), limit=200)
            if client.user is not None and message.author.id == client.user.id
        ]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def live(tmp_path_factory: pytest.TempPathFactory) -> AsyncIterator[Live]:
    settings = settings_from_env(os.environ)
    if settings is None:
        if os.environ.get(REQUIRE) == "1":
            pytest.fail(f"{REQUIRE}=1 but none of {', '.join(NAMES)} is set")
        pytest.skip(f"no live Discord settings ({', '.join(NAMES)})")
    state = tmp_path_factory.mktemp("live")
    config = load_config(bot_env(settings, state, REPO))

    # The runner has no Codex CLI: report a good login so on_ready and the login watch neither
    # crash nor take it as a lost login.
    async def logged_in(_config) -> str:
        return "整合測試：不檢查 Codex 登入（視為有效）"

    # Operator alerts DM the test bot's owner; a test run must not.
    alerts: list[str] = []

    async def no_dm(kind: str, text: str, cooldown: bool = True) -> None:
        alerts.append(kind)

    started = discord.utils.time_snowflake(discord.utils.utcnow()) - 1
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(bot_module, "codex_login_status", logged_in)
        client = DiscordCodexClient(config)
        patch.setattr(client.alerts, "_send", no_dm)
        try:
            runner = await _start(client, settings.token)
        except BaseException:
            await client.close()  # a failed login leaves its HTTP session open
            raise
        channel = None
        try:
            async with asyncio.timeout(STEP_SECONDS):
                channel = client.get_channel(settings.channel_id) or await client.fetch_channel(
                    settings.channel_id
                )
            # Before any test posts: a channel ID from another guild must stop every test,
            # not only the preflight, or they would post there past the Bot's access checks.
            guild_id = getattr(getattr(channel, "guild", None), "id", None)
            if guild_id != settings.guild_id:
                pytest.fail("the test channel is not in the test guild")
            # Also before any post: without Read Message History the cleanup could not see,
            # and so could not delete, what the tests posted.
            missing, _ = permission_gaps(channel.permissions_for(channel.guild.me))
            if missing:
                pytest.fail(f"the test bot lacks, in the test channel: {describe(missing)}")
            yield Live(client, settings, channel, run_marker(os.environ), alerts)
        finally:
            # Every message the test bot posted in the channel during the run, whichever
            # feature posted it.
            deleted, left, problem = 0, None, ""
            if channel is not None:
                try:
                    for message in await _ours_since(client, channel, started):
                        with contextlib.suppress(discord.NotFound):
                            await message.delete()
                        deleted += 1
                    # Read the channel again: what is still there is what the cleanup missed.
                    left = len(await _ours_since(client, channel, started))
                except (discord.HTTPException, TimeoutError) as error:
                    problem = type(error).__name__
            await client.close()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(runner, STEP_SECONDS)
            outcome = f"{left} left in the test channel" if left is not None else problem
            _summary(f"Cleanup: deleted {deleted} test message(s); {outcome}.")
            if left != 0 and channel is not None:
                pytest.fail(f"test messages left in the test channel: {left or problem}")


async def test_preflight_permissions_and_intents(live: Live) -> None:
    """Fails naming every permission the Bot needs that the test bot lacks in the test channel
    (threads under it inherit the channel's). Optional ones only warn. A bot deleting or editing
    its own messages needs no permission, so the live link-cleaning test cannot prove Manage
    Messages works on a member's message: this check is what shows it is granted."""
    guild = live.channel.guild
    missing, optional = permission_gaps(live.channel.permissions_for(guild.me))
    assert not missing, f"the test bot lacks, in the test channel: {describe(missing)}"
    _summary(
        "Preflight: all required permissions granted; optional missing: "
        + (", ".join(need.label for need in optional) or "none")
    )
    if optional:
        warnings.warn(
            f"optional permission(s) not granted, so their paths run in the lesser form: "
            f"{describe(optional)}",
            stacklevel=1,
        )
    # Login with the Message Content intent already worked (a bot without it is refused);
    # check the portal switch too, so a later change shows up here by name.
    assert live.client.intents.message_content
    info = await live.client.application_info()
    flags = info.flags
    assert flags.gateway_message_content or flags.gateway_message_content_limited, (
        "Message Content Intent is off in the Developer Portal"
    )
    assert info.owner is not None and await live.client.alerts.resolve_owner()


async def test_slash_commands_registered_as_the_bot_defines_them(live: Live) -> None:
    client = live.client
    guild = discord.Object(id=live.settings.guild_id)

    def options(command: dict) -> list[tuple]:
        return sorted(
            (o["name"], int(o["type"]), bool(o.get("required", False)))
            for o in command.get("options", [])
        )

    local = {
        command.name: options(command.to_dict(client.tree))
        for command in client.tree.get_commands(guild=guild)
    }
    async with asyncio.timeout(STEP_SECONDS):
        remote = {
            command.name: options(command.to_dict())
            for command in await client.tree.fetch_commands(guild=guild)
        }
    assert local, "the Bot's command tree is empty"
    assert remote == local


async def test_mention_answer_round_trip(live: Live, tmp_path: Path) -> None:
    """The @mention pipeline from the access check to delivery: typing, the placeholder, the
    reply to the question with its image and buttons, the split follow-ups, and the default
    allowed_mentions on model text."""
    line = "整合測試的回答會切成多則訊息，每則都在 Discord 的長度上限內。@everyone 不該被提及。"
    answer = "\n".join(f"{live.marker} 第 {n} 行：{line}" for n in range(1, 41))
    generated = tmp_path / "generated"
    generated.mkdir()
    image = generated / "answer.png"
    image.write_bytes(PNG)
    calls: list[str] = []

    async def fake_answer(prompt, attachments, guild_id, user_id, **_kw) -> CodexResult:
        calls.append(prompt)
        return CodexResult(text=answer, images=(image,), generated_dir=generated)

    client = live.client
    question = await live.post(
        f"<@{live.me}> {live.marker}：Bot 能正常回答嗎？",
        allowed_mentions=discord.AllowedMentions(users=[client.user]),
    )
    client._answer = fake_answer  # the model call; the rest is the Bot's own code
    try:
        async with asyncio.timeout(STEP_SECONDS * 4):
            await client.on_message(AsMember(question))
    finally:
        del client._answer
    assert calls == [f"{live.marker}：Bot 能正常回答嗎？"]

    chunks = split_discord_message(answer)
    sent = await live.after(question)
    assert [m.content for m in sent] == chunks
    first = sent[0]
    assert first.reference is not None and first.reference.message_id == question.id
    assert [a.filename for a in first.attachments] == ["answer.png"]
    custom_ids = [
        child.custom_id for row in first.components for child in row.children if child.custom_id
    ]
    template = AnswerButton.__discord_ui_compiled_template__
    assert any(template.fullmatch(custom_id) for custom_id in custom_ids), custom_ids
    for n, message in enumerate(sent):
        assert len(message.content) <= DISCORD_MESSAGE_LIMIT
        assert not message.mention_everyone and not message.role_mentions
        # The client's default may ping the member who asked, by replying; the answer text
        # pings no one. The follow-ups are no replies.
        allowed = [[], [question.author.id]] if n == 0 else [[]]
        assert [user.id for user in message.mentions] in allowed
    assert not generated.exists(), "the answer's generated images were not cleaned up"


async def test_linkclean_on_a_links_only_message(live: Live) -> None:
    """Link cleaning as a member's links-only message starts it. With Manage Messages the
    original is replaced (repost first, then the delete); without it the clean link is appended.
    The original here is the test bot's own, which it may delete without the permission, so
    this shows the send and delete order and the mentions, not that Manage Messages works on a
    member's message: the preflight shows the permission is granted."""
    original = await live.post(
        "https://example.com/dcb-integration?utm_source=dcb&utm_medium=ci",
        allowed_mentions=discord.AllowedMentions.none(),
    )
    async with asyncio.timeout(STEP_SECONDS * 2):
        await live.client.on_message(AsMember(original))
    sent = await live.after(original)
    can_replace = live.channel.permissions_for(live.channel.guild.me).manage_messages
    if can_replace:
        assert await live.fetch(original.id) is None, "the links-only message was not replaced"
        assert [m.content for m in sent] == [f"<@{live.me}>\nhttps://example.com/dcb-integration"]
        assert [u.id for u in sent[0].mentions] == [live.me]
    else:
        assert await live.fetch(original.id) is not None
        assert [m.content for m in sent] == ["https://example.com/dcb-integration"]
        assert not sent[0].mentions
    assert not sent[0].mention_everyone and not sent[0].role_mentions
    custom_ids = [child.custom_id for row in sent[0].components for child in row.children]
    assert custom_ids == [f"inmu:delete-link:{live.me}"], "the poster's delete button is missing"


async def test_reminder_delivery(live: Live) -> None:
    anchor = await live.post(f"{live.marker}：提醒測試開始")
    item = {
        "id": 0,
        "guild_id": live.settings.guild_id,
        "channel_id": live.channel.id,
        "user_id": live.me,
        "text": f"{live.marker} 提醒測試 @everyone",
    }
    async with asyncio.timeout(STEP_SECONDS):
        await live.client._fire_reminder(item)
    sent = await live.after(anchor)
    assert len(sent) == 1
    assert sent[0].content == f"⏰ <@{live.me}> 提醒：{item['text']}"
    assert [u.id for u in sent[0].mentions] == [live.me]
    assert not sent[0].mention_everyone


# IDs no Discord account has (accounts start in 2015, far above these): a reminder can name
# them without pinging anyone in the test server.
NOBODY_SETTER = 1
NOBODY_TARGET = 2


async def test_reminder_for_someone_other_than_its_setter(live: Live) -> None:
    """A reminder set for someone else (target_id) or a group (target_ids) pings its targets,
    and names the setter in the text without pinging them. Only the test bot itself is a real
    account here, so no member of the test server is pinged; the setter and the second group
    member are IDs no account has, which Discord shows but cannot notify. The allowed_mentions
    sent for real members is covered offline by test_fire_reminder_mentions_only_the_member in
    tests/test_bot.py."""
    for item in (
        {"target_id": live.me},
        {"target_ids": [live.me, NOBODY_TARGET]},
    ):
        anchor = await live.post(f"{live.marker}：代設提醒測試")
        item |= {
            "id": 0,
            "guild_id": live.settings.guild_id,
            "channel_id": live.channel.id,
            "user_id": NOBODY_SETTER,
            "text": f"{live.marker} 幫別人設的提醒，<@{NOBODY_TARGET}> 在文字裡只顯示不提及",
        }
        async with asyncio.timeout(STEP_SECONDS):
            await live.client._fire_reminder(item)
        sent = await live.after(anchor)
        assert len(sent) == 1
        targets = " ".join(f"<@{t}>" for t in item.get("target_ids") or [item["target_id"]])
        assert sent[0].content == f"⏰ {targets} 提醒：{item['text']}（<@{NOBODY_SETTER}> 設的）"
        # Only the targets are pinged; the setter and a mention typed in the text are not.
        # Discord lists only accounts it resolves, so the target with no account is absent.
        assert [u.id for u in sent[0].mentions] == [live.me]
        assert not sent[0].mention_everyone and not sent[0].role_mentions


async def test_wish_notice_delivery(live: Live) -> None:
    question = await live.post(f"{live.marker}：許願通知測試")
    now = discord.utils.utcnow().isoformat()
    wish = Wish(
        id=0,
        guild_id=live.settings.guild_id,
        channel_id=live.channel.id,
        message_id=question.id,
        user_id=live.me,
        title=f"{live.marker} @everyone",
        original="",
        need="",
        feasibility="",
        alternatives="",
        asked="",
        status="done",
        note="",
        created_at=now,
        updated_at=now,
    )
    notice = WishNotice(
        id=0,
        wish_id=0,
        status="done",
        note="整合測試",
        state="pending",
        attempts=0,
        last_error="",
        created_at=now,
        delivered_at=None,
        wish=wish,
    )
    async with asyncio.timeout(STEP_SECONDS):
        await live.client._deliver_wish_notice(notice)
    sent = await live.after(question)
    assert len(sent) == 1
    assert sent[0].content.startswith(f"<@{live.me}> 你的願望 #0")
    assert "已完成" in sent[0].content and "開發者說明：整合測試" in sent[0].content
    assert sent[0].reference is not None and sent[0].reference.message_id == question.id
    assert [u.id for u in sent[0].mentions] == [live.me]
    assert not sent[0].mention_everyone


async def test_linkclean_reposts_a_message_with_its_text(live: Live) -> None:
    """A message that carries text is reposted with it and deleted, and read back from Discord
    the repost still counts as its author's words: that rests on the mention and the delete
    button Discord returns with it."""
    if not live.channel.permissions_for(live.channel.guild.me).manage_messages:
        pytest.skip("without Manage Messages the original stays; the links-only test covers that")
    text = f"{live.marker}：**看這個** {{}}\n> 第二行 @everyone"
    original = await live.post(
        text.format("https://example.com/dcb-text?utm_source=dcb"),
        allowed_mentions=discord.AllowedMentions.none(),
    )
    async with asyncio.timeout(STEP_SECONDS * 2):
        await live.client.on_message(AsMember(original))
    assert await live.fetch(original.id) is None, "the original was not deleted"
    [repost] = await live.after(original)
    words = text.format("https://example.com/dcb-text")
    assert repost.content == f"<@{live.me}>\n{words}"
    assert not repost.mention_everyone and [u.id for u in repost.mentions] == [live.me]
    author, said = spoken(repost)
    assert (author.id, said) == (live.me, words)


async def test_history_reads(live: Live) -> None:
    """The reads behind /summary, a question's context, <history/>, earlier turns and emoji
    backfill: the channel's recent messages, one found by id, by words and by date, the archived
    thread list, and the guild's emoji list from on_ready."""
    posted = await live.post(f"{live.marker}：歷史紀錄測試")
    async with asyncio.timeout(STEP_SECONDS):
        messages, cut = await recent_messages(live.channel, 5, None)
    assert not cut and messages[-1].id == posted.id
    bot_id = live.me
    async with asyncio.timeout(STEP_SECONDS):
        recent = await channel_history.recent(live.channel, posted.id + 1, bot_id)
    last = json.loads(recent.splitlines()[-1])
    assert last["id"] == str(posted.id) and last["text"] == posted.content and last["you"] is True
    assert len(recent.splitlines()) <= channel_history.RECENT_COUNT
    # The gateway names members without the privileged members intent.
    assert [m.id for m in await channel_history._members(live.channel, user_ids=[bot_id])] == [
        bot_id
    ]
    today = posted.created_at.astimezone(channel_history.TAIPEI).strftime("%Y-%m-%d")
    for read in (
        f'around="{posted.id}" limit="1"',
        f'query="{live.marker}" limit="5"',
        f'after="{today}" before="{posted.id + 1}" query="{live.marker}" author="{bot_id}"',
    ):
        async with asyncio.timeout(STEP_SECONDS):
            block, _ = await channel_history.read_history(
                live.channel, read, bot_id, live.client.config
            )
        assert f'"id": "{posted.id}"' in block, read
    async with asyncio.timeout(STEP_SECONDS):
        async for _ in live.channel.archived_threads(limit=1):
            pass
    deadline = time.monotonic() + STEP_SECONDS
    while live.settings.guild_id not in live.client._emoji_cache:
        assert time.monotonic() < deadline, "on_ready did not load the guild's emoji list"
        await asyncio.sleep(0.5)


async def test_no_owner_alerts(live: Live) -> None:
    """Last: nothing above made the Bot alert its owner (a failed backend, a lost login)."""
    assert live.alerts == []

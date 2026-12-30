"""The messages the visual check draws, produced by the Bot's own send paths.

Each scenario runs real Bot code (`send_answer`, which the 🔁 button and every follow-up answer
use, and `_run_tracked`, which paints the "thinking" placeholder) against a sink. The offline
sink records what the Bot hands discord.py; the live sink (integration/test_visual_live.py)
sends it to the test channel and reads each message back from Discord's API. Either way a
message becomes the API's own shape, `{"content": ..., "components": [...]}`, which is all
render.py draws."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from discord_codex_bot.bot import DiscordCodexClient
from discord_codex_bot.codex import CodexResult
from discord_codex_bot.config import load_config
from integration.live import LiveSettings, bot_env

REPO = Path(__file__).resolve().parents[2]
GUILD = 111111111111111111
CHANNEL = 222222222222222222
USER = 333333333333333333
BOT = 123456789012345678

MARKDOWN_ANSWER = "\n".join(
    [
        "## 建立虛擬環境",
        "在專案資料夾裡執行 `uv venv`，再用 **uv sync** 照 lockfile 安裝。",
        "",
        "1. 建立：`uv venv`",
        "2. 安裝：`uv sync --frozen`",
        "3. 執行：`uv run pytest`",
        "",
        "```bash",
        "uv venv",
        'uv run python -c "print(\'<hello>\')"',
        "```",
        "> 注意：*不要* 把 `.venv` 提交進 git。",
        "- 文件：[uv 說明](https://docs.astral.sh/uv/)",
        "- 小提醒：__lockfile__ 要一起提交，~~手動改版本~~ ||別這樣做||",
        "-# 以上整理自官方文件",
    ]
)
LONG_LINE = "長回答會被切成好幾則訊息，每一則都在 Discord 的 2000 字上限內，從換行處切開。"

# name -> (prompt, answer text, resumed)
ANSWERS: dict[str, tuple[str, str, bool]] = {
    "answer-short": ("今天台北天氣如何？", "今天台北多雲，下午有短暫陣雨，出門記得帶傘。", False),
    "answer-markdown": ("幫我整理 Python 虛擬環境的用法", MARKDOWN_ANSWER, False),
    "answer-long-split": (
        "請寫一段很長的回答",
        "\n".join(f"第 {n} 行：{LONG_LINE}" for n in range(1, 61)),
        False,
    ),
    "answer-resumed-long-prompt": (
        "".join(
            f"這是第 {n} 句很長的問題，用來測試超過三百字的問題會被截斷。" for n in range(1, 16)
        ),
        "接續上一段對話：問題超過三百字時，引用只留前三百字並加上刪節號。",
        True,
    ),
}
STREAMED = "串流中的部分回答：模型還在寫，Bot 每隔幾秒更新一次這則訊息"
# The successive states of the "thinking" placeholder, in the order _run_tracked paints them.
PLACEHOLDERS = ("placeholder-thinking", "placeholder-streaming", "placeholder-cancelled")
NAMES = (*ANSWERS, *PLACEHOLDERS)

Payload = dict[str, Any]


def payload(content: str | None, view) -> Payload:
    """What Discord stores for a message the Bot sends with this content and view."""
    return {"content": content or "", "components": view.to_components() if view else []}


def from_api(message: dict[str, Any]) -> Payload:
    """The same fields out of a message object read back from Discord's API."""
    return {"content": message.get("content", ""), "components": message.get("components", [])}


def offline_client(state: Path) -> DiscordCodexClient:
    """A client built from the same environment as the live check, with a token-shaped dummy:
    nothing here logs in."""
    head = base64.urlsafe_b64encode(str(BOT).encode()).decode().rstrip("=")
    settings = LiveSettings(f"{head}.AAAAAA.visual-offline", GUILD, CHANNEL)
    return DiscordCodexClient(load_config(bot_env(settings, state, REPO)))


class Sink(Protocol):
    def destination(self) -> Any:
        """A fresh `.send`-able destination for one answer."""

    async def messages(self, destination: Any) -> list[Payload]:
        """What that destination ended up holding, as API payloads."""

    async def show(self, text: str, view) -> None:
        """Paint the placeholder (sent the first time, edited after)."""

    async def placeholder(self) -> Payload:
        """The placeholder as it stands now."""


class Recorder:
    def __init__(self) -> None:
        self.sent: list[Payload] = []

    async def send(self, content=None, *, files=None, view=None, **_ignored):
        self.sent.append(payload(content, view))


class OfflineSink:
    """Records what the Bot passes to discord.py; no network."""

    def __init__(self) -> None:
        self._shown: Payload | None = None

    def destination(self) -> Recorder:
        return Recorder()

    async def messages(self, destination: Recorder) -> list[Payload]:
        return destination.sent

    async def show(self, text: str, view) -> None:
        self._shown = payload(text, view)

    async def placeholder(self) -> Payload:
        assert self._shown is not None
        return self._shown


async def drive(client: DiscordCodexClient, sink: Sink, *, guild_id: int = GUILD) -> dict:
    """Every scenario's messages, keyed by name in NAMES order."""
    out: dict[str, list[Payload]] = {}
    for name, (prompt, text, resumed) in ANSWERS.items():
        destination = sink.destination()
        await client.send_answer(
            destination, prompt, CodexResult(text=text, resumed=resumed), guild_id, USER
        )
        out[name] = await sink.messages(destination)

    states: list[Payload] = []
    streamed = asyncio.Event()

    async def show(text: str, view) -> None:
        await sink.show(text, view)
        states.append(await sink.placeholder())

    async def start(_on_video_slow: Callable, on_delta: Callable) -> CodexResult:
        await on_delta(STREAMED)
        streamed.set()
        await asyncio.Event().wait()  # until cancelled, as a member's ❌ does
        raise AssertionError("not cancelled")

    key = "visual-placeholder"
    runner = asyncio.create_task(client._run_tracked(key, USER, show, start))
    await asyncio.wait_for(streamed.wait(), 30)
    client.active[key].cancel()
    if await asyncio.wait_for(runner, 30) is not None:
        raise AssertionError("the cancelled placeholder returned an answer")
    if len(states) != len(PLACEHOLDERS):
        raise AssertionError(f"expected {len(PLACEHOLDERS)} placeholder states, got {len(states)}")
    for name, state in zip(PLACEHOLDERS, states, strict=True):
        out[name] = [state]
    return out

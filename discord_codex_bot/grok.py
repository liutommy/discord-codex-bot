"""Grok as a model provider: member turns answered by the xsearch sidecar's /chat — Grok Build
on the operator's SuperGrok / X Premium+ plan, with no client tools (the sidecar guarantees it;
see xsearch/server.py). The Bot's own <web>/<fetch>/<run> loop works here as for every backend,
and Grok's server-side X search is available to the model directly.

The sidecar starts every session from an empty home, so Grok keeps no conversation: like the
routers, the Bot keeps a transcript (thread id `gk-…`) and replays it within GROK_HISTORY_CHARS.

Images go along with the turn (base64 in the request); the sidecar hands them to Grok through
the one tool such a session gets. It takes PNG and JPEG within its size limits — anything else
makes the turn unavailable here, so the chain answers it on the next backend as before.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import aiohttp

from . import computer, imagegen
from .backends import BackendUnavailable, ThreadLost
from .codex import CodexResult, _prompt, output_style
from .config import Config
from .memory import atomic_write
from .openrouter import STEP, _system_prompt, message_text, question_at, trim_history

LOGGER = logging.getLogger(__name__)
THREAD_PREFIX = "gk-"
THREAD_ID = re.compile(r"gk-[0-9a-f]{16}")
CATALOG_SECONDS = 6 * 3600
USAGE_SECONDS = 60
# What the sidecar accepts (xsearch/server.py): PNG or JPEG by content, bounded in count and size.
IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGES_BYTES = 16 * 1024 * 1024
# The longest prompt the sidecar's /chat takes (xsearch/server.py MAX_PROMPT_CHARS); past it the
# request is a 400. A member's message, four 20k files, three 20k pages and the replayed
# conversation can add up to more, so run_grok cuts (`_fit`) before sending.
MAX_PROMPT_CHARS = 200_000
ROLES_CHARS = 5_000  # room for what render_history writes around each message
CUT_TAIL = "\n…（超過長度上限，以下省略）"
CUT_HEAD = "（超過長度上限，較早的部分省略）…\n"
# What `_fit` cuts, in this order, until the prompt fits: the replayed transcript (oldest turn
# first), then EARLIER_CONVERSATION (oldest text first), LINKS, FILES and MEMORY (from the end),
# and last the work already done for this message (oldest text first).
# The member's own message and the quoted one are never cut; a prompt still too long after all
# of that is GrokUnavailable, so the next backend in the chain answers it.
CUT_ORDER = ("history", "links", "files", "memory", "work")
NEWEST_LAST = ("history", "work")  # cut from the start: the newest part matters most


class GrokUnavailable(BackendUnavailable):
    """Grok cannot answer this turn right now; the next backend in the chain should."""

    label = "服務異常"


class GrokQuota(GrokUnavailable):
    label = "額度用完"


class GrokLogin(GrokUnavailable):
    label = "登入失效"


class GrokBusy(GrokUnavailable):
    label = "忙碌"


class GrokImages(GrokUnavailable):
    """Images Grok is not handed: a format other than PNG/JPEG, or past the sidecar's limits."""

    label = "圖片格式或大小不支援"


class GrokRefused(GrokUnavailable):
    """The sidecar refused the session: it was not the locked-down one (a prompt injection
    that got a tool call through, or Grok's output format changed). Its answer is never used."""

    label = "安全檢查未通過"


class GrokBadRequest(RuntimeError):
    """The Bot asked for something the sidecar will not do (unknown model or effort, prompt
    too long): a bug or a stale choice, reported as is rather than hidden by a fallback."""


_STATUS = {401: GrokLogin, 402: GrokQuota, 429: GrokBusy, 503: GrokRefused}


@dataclass(frozen=True, slots=True)
class GrokModel:
    id: str
    name: str
    efforts: tuple[str, ...]
    default_effort: str


_catalog: tuple[float, list[GrokModel]] = (0.0, [])
_usage: tuple[float, dict | None] = (0.0, None)


def enabled(config: Config) -> bool:
    return bool(config.xsearch_url)


async def _call(config: Config, method: str, path: str, body: dict | None, limit: float) -> dict:
    if not enabled(config):
        raise GrokUnavailable("Grok is not configured (XSEARCH_URL)")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=limit)) as session:
            # UTF-8, not `json=` (which escapes every CJK character into six ASCII bytes)
            data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
            async with session.request(
                method,
                f"{config.xsearch_url.rstrip('/')}{path}",
                data=data,
                headers={"Content-Type": "application/json"},
            ) as response:
                payload = await response.json(content_type=None)
                status = response.status
    except (aiohttp.ClientError, TimeoutError, ValueError) as error:
        raise GrokUnavailable(f"Grok sidecar unreachable: {type(error).__name__}") from error
    if status == 200 and isinstance(payload, dict):
        return payload
    detail = payload.get("error", "") if isinstance(payload, dict) else ""
    if status == 400:
        raise GrokBadRequest(f"Grok refused the request: {detail}")
    raise _STATUS.get(status, GrokUnavailable)(f"Grok HTTP {status}: {detail}")


async def models(config: Config) -> list[GrokModel]:
    """The models this plan offers with their effort menus, cached CATALOG_SECONDS; [] when the
    sidecar cannot say (Grok then simply is not offered)."""
    global _catalog
    fetched_at, cached = _catalog
    if cached and time.monotonic() - fetched_at < CATALOG_SECONDS:
        return cached
    try:
        payload = await _call(config, "GET", "/models", None, 90)
    except (GrokUnavailable, GrokBadRequest) as error:
        LOGGER.warning("Grok model catalog unavailable: %s", error)
        return cached
    parsed = [
        GrokModel(
            str(m.get("id")),
            str(m.get("name") or m.get("id")),
            tuple(str(e) for e in m.get("efforts") or []),
            str(m.get("default_effort") or ""),
        )
        for m in payload.get("models") or []
        if isinstance(m, dict) and m.get("id")
    ]
    if parsed:
        _catalog = (time.monotonic(), parsed)
    return parsed or cached


def cached_models() -> list[GrokModel]:
    return list(_catalog[1])


def cached_model(model_id: str) -> GrokModel | None:
    """From the last catalog read, without I/O (for choosing an effort synchronously)."""
    return next((m for m in _catalog[1] if m.id == model_id), None)


async def usage(config: Config) -> dict | None:
    """{"weekly_percent", "reset_at", "live"} of the plan, cached USAGE_SECONDS; None if the
    sidecar cannot read it (callers then do not gate on it)."""
    global _usage
    fetched_at, cached = _usage
    if cached is not None and time.monotonic() - fetched_at < USAGE_SECONDS:
        return cached
    try:
        reading = await _call(config, "GET", "/usage", None, 15)
    except (GrokUnavailable, GrokBadRequest) as error:
        LOGGER.info("Grok usage unavailable: %s", error)
        return cached
    _usage = (time.monotonic(), reading)
    return reading


def transcript_path(config: Config, thread_id: str) -> Path:
    if not THREAD_ID.fullmatch(thread_id):
        raise ValueError("not a Grok thread id")
    return config.grok_dir / f"{thread_id}.json"


def load_transcript(config: Config, thread_id: str) -> list[dict]:
    if not THREAD_ID.fullmatch(thread_id):
        return []
    try:
        data = json.loads(transcript_path(config, thread_id).read_text("utf-8"))
        messages = data.get("messages")
        return messages if isinstance(messages, list) else []
    except (OSError, ValueError):
        return []


def render_history(messages: Sequence[dict]) -> str:
    """Earlier turns as text: Grok takes one prompt per session, not a message list."""
    lines = []
    for message in messages:
        who = "成員" if message.get("role") == "user" else "前輩"
        lines.append(f"[{who}]\n{message_text(message.get('content'))}")
    return "\n\n".join(lines)


async def run_grok(
    user_prompt: str,
    config: Config,
    model: str,
    effort: str = "",
    images: Sequence[Path] = (),
    resume: str = "",
    memory: str = "",
    raw: bool = False,
    personal_style: str = "",
    schema: Path | None = None,
    plain: bool = False,
    links: str = "",
    help: str = "",
    files: str = "",
    on_delta=None,
    speaker: int | None = None,
    history: str = "",
    entry: str = "",
    recent: str = "",
    work: str = "",
) -> CodexResult:
    """One turn on Grok with the same contract as run_codex."""
    encoded = await asyncio.to_thread(_encode_images, images) if images else []
    style = output_style(config)

    def compose(parts: dict[str, str]) -> str:
        if raw:
            return user_prompt
        return _prompt(
            user_prompt,
            parts["memory"],
            style,
            personal_style,
            parts["links"],
            help,
            parts["files"],
            speaker,
            history=parts["history"],
            image_gen=imagegen.prompt_note(config),
            computer=computer.prompt_note(config),
            entry=entry,
            recent=recent,
            work=parts["work"],
        )

    earlier = load_transcript(config, resume) if resume else []
    if resume and not earlier:
        raise ThreadLost(f"no transcript of {resume}")
    thread_id = resume or THREAD_PREFIX + uuid.uuid4().hex[:16]
    # Between two steps of an answer the work so far gets all the room there is.
    budget = config.grok_history_chars
    if raw and (at := question_at(earlier)) is not None:
        question = message_text(earlier[at].get("content"))
        budget = MAX_PROMPT_CHARS - ROLES_CHARS - len(question) - len(user_prompt)
    kept = trim_history(earlier, budget, working=raw)
    parts = {"history": history, "links": links, "files": files, "memory": memory, "work": work}
    if raw:  # the caller's prompt as is: nothing of it is a part to cut
        parts = dict.fromkeys(parts, "")
    full, prompt = _fit(compose, parts, kept)
    body = {
        "prompt": full,
        "system": _system_prompt(config, plain),
        "model": model,
        "effort": effort,
    }
    if encoded:
        body["images"] = encoded
    answer = await _call(config, "POST", "/chat", body, config.xsearch_timeout_seconds + 120)
    text = str(answer.get("text") or "").strip()
    if not text:
        raise GrokUnavailable("Grok returned no text")
    stored = prompt + (f"\n\n[附圖 {len(images)} 張]" if images else "")
    _save_transcript_to(config, thread_id, model, earlier, stored, text, step=raw)
    return CodexResult(text, (), None, thread_id, bool(resume))


def _whole(kept: Sequence[dict], prompt: str) -> str:
    if not kept:
        return prompt
    return f"以下是先前的對話：\n\n{render_history(kept)}\n\n——\n\n現在的訊息：\n\n{prompt}"


def _fit(compose, parts: dict[str, str], kept: list[dict]) -> tuple[str, str]:
    """(the whole prompt, this turn's own part) within MAX_PROMPT_CHARS, cut in CUT_ORDER.
    `parts` is changed in place; `compose(parts)` builds this turn's prompt from them."""
    prompt = compose(parts)
    whole = _whole(kept, prompt)
    if len(whole) <= MAX_PROMPT_CHARS:
        return whole, prompt
    before, cut = len(whole), []
    while kept and len(whole) > MAX_PROMPT_CHARS:
        kept = kept[1:]
        whole = _whole(kept, prompt)
        cut[:] = ["transcript"]
    for name in CUT_ORDER:
        value = parts[name]  # every cut is taken from the whole value: one mark, never two
        mark = CUT_HEAD if name in NEWEST_LAST else CUT_TAIL
        room = len(value) - len(mark)
        while len(whole) > MAX_PROMPT_CHARS and parts[name]:
            room -= len(whole) - MAX_PROMPT_CHARS
            if room <= 0:
                parts[name] = ""
            elif name in NEWEST_LAST:
                parts[name] = mark + value[-room:]
            else:
                parts[name] = value[:room] + mark
            prompt = compose(parts)
            whole = _whole(kept, prompt)
            if name not in cut:
                cut.append(name)
    if len(whole) > MAX_PROMPT_CHARS:
        raise GrokUnavailable(f"prompt of {len(whole)} chars is past Grok's {MAX_PROMPT_CHARS}")
    LOGGER.warning(
        "Grok prompt cut to fit %d chars: %s (was %d)", MAX_PROMPT_CHARS, ", ".join(cut), before
    )
    return whole, prompt


def _encode_images(images: Sequence[Path]) -> list[str]:
    """The images as the sidecar takes them, or GrokImages when it would not take them all."""
    if len(images) > MAX_IMAGES:
        raise GrokImages(f"{len(images)} images; Grok takes at most {MAX_IMAGES}")
    encoded, total = [], 0
    for path in images:
        data = path.read_bytes()
        total += len(data)
        if not data.startswith(IMAGE_MAGIC):
            raise GrokImages(f"{path.suffix or 'image'} is not PNG or JPEG")
        if len(data) > MAX_IMAGE_BYTES or total > MAX_IMAGES_BYTES:
            raise GrokImages("images too large for Grok")
        encoded.append(base64.b64encode(data).decode("ascii"))
    return encoded


def _save_transcript_to(
    config: Config,
    thread_id: str,
    model: str,
    history: list[dict],
    prompt: str,
    text: str,
    step: bool = False,
) -> None:
    messages = history + [
        {"role": "user", "content": prompt, **({STEP: True} if step else {})},
        {"role": "assistant", "content": text},
    ]
    payload = {"model": model, "at": time.time(), "messages": messages}
    # The conversation lives only here: a write that dies part-way must leave the old file.
    atomic_write(transcript_path(config, thread_id), json.dumps(payload, ensure_ascii=False))

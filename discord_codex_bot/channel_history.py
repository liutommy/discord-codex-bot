"""What was said in the channel a member asks in: its latest messages go with every question
(RECENT_MESSAGES), and `<history/>` reads anything older, whoever wrote it. `<earlier/>`
(earlier.py) is narrower: one member's own turns with the Bot, checked against their author."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import discord

from . import tags
from .config import Config
from .earlier import FETCH_ERRORS, download_images

LOGGER = logging.getLogger(__name__)
TAIPEI = timezone(timedelta(hours=8))
RECENT_COUNT = 10
# Every question carries these messages, so a long one is cut; <history/> reads it whole.
RECENT_TEXT_CHARS = 800
EMBED_TEXT_CHARS = 300
DEFAULT_LIMIT = 50
MAX_LIMIT = 100
# Discord offers a bot no message search: words and authors are matched here, over at most this
# many messages per read (100 per request). The result says where the next read goes on.
MAX_SCAN = 1000
MAX_READS_PER_ROUND = 3

HISTORY_TAG = re.compile(r'<history((?:\s+[a-z]{1,12}="[^"<>\n]{0,200}")*)\s*/>')
_ATTRIBUTE = re.compile(r'([a-z]{1,12})="([^"]*)"')
_NAMES = frozenset(("before", "after", "around", "limit", "author", "query", "images"))
_MESSAGE_ID = re.compile(r"[0-9]{17,20}")
_DATES = ("%Y-%m-%d %H:%M", "%Y-%m-%d")


@dataclass(frozen=True, slots=True)
class HistoryRead:
    """One read of the channel. The positions are Discord ids: `before` and `after` exclusive,
    `around` alone. Oldest first from `after` when it is given, else back from `before`."""

    before: int | None = None
    after: int | None = None
    around: int | None = None
    limit: int = DEFAULT_LIMIT
    author: str = ""
    words: tuple[str, ...] = ()
    images: bool = False


def _position(value: str) -> int:
    """A message id, or the id a message sent at that Taipei time would have."""
    if _MESSAGE_ID.fullmatch(value):
        return int(value)
    for form in _DATES:
        try:
            moment = datetime.strptime(value, form).replace(tzinfo=TAIPEI)
        except ValueError:
            continue
        return max(1, discord.utils.time_snowflake(moment))
    raise ValueError(f'"{value}" is neither a message id nor YYYY-MM-DD or YYYY-MM-DD HH:MM')


def parse(attributes: str) -> HistoryRead:
    """The read a tag asks for. Raises ValueError, worded for the model, on one that cannot be
    carried out as written."""
    given = {name: value.strip() for name, value in _ATTRIBUTE.findall(attributes)}
    given = {name: value for name, value in given.items() if value}
    if unknown := sorted(given.keys() - _NAMES):
        raise ValueError(f"unknown attribute {', '.join(unknown)}")
    if "around" in given and given.keys() & {"before", "after", "author", "query"}:
        raise ValueError("around takes only limit and images with it")
    limit = given.get("limit", str(DEFAULT_LIMIT))
    if not re.fullmatch(r"[0-9]{1,6}", limit):
        raise ValueError("limit is a number")
    after = given.get("after")
    return HistoryRead(
        before=_position(given["before"]) if "before" in given else None,
        # A time includes the messages of that very moment; an id excludes its message.
        after=None
        if after is None
        else _position(after) - (0 if _MESSAGE_ID.fullmatch(after) else 1),
        around=_position(given["around"]) if "around" in given else None,
        limit=min(MAX_LIMIT, max(1, int(limit))),
        author=given.get("author", "").lstrip("@").casefold(),
        words=tuple(w.strip().casefold() for w in given.get("query", "").split("|") if w.strip()),
        images=given.get("images") == "1",
    )


def requested(text: str) -> list[str]:
    """The attributes of each live <history/> in `text`, without repeats."""
    return list(dict.fromkeys(tags.findall(HISTORY_TAG, text)))


def _parts(message: Any) -> tuple[Any, ...]:
    """The message, and what it forwards: a forward has no text of its own."""
    return (message, *(getattr(message, "message_snapshots", None) or ()))


def _cut(text: str | None, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "…[cut]"


def record(message: Any, bot_id: int, text_chars: int | None = None) -> dict[str, Any] | None:
    """One message as the model reads it; None for one with nothing in it (a join notice)."""
    parts = _parts(message)
    text = "\n".join(p.content.strip() for p in parts if (p.content or "").strip())
    files = [a.filename for p in parts for a in p.attachments]
    embeds = [
        {
            key: _cut(value, EMBED_TEXT_CHARS)
            for key in ("url", "title", "description")
            if (value := getattr(embed, key, None))
        }
        for p in parts
        for embed in p.embeds
    ]
    embeds = [embed for embed in embeds if embed]
    if not text and not files and not embeds:
        return None
    found: dict[str, Any] = {
        "id": str(message.id),
        "time": message.created_at.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M"),
        "author": message.author.display_name,
        "author_id": str(message.author.id),
    }
    if message.author.id == bot_id:
        found["you"] = True
    elif message.author.bot:
        found["bot"] = True
    if len(parts) > 1:
        found["forwarded"] = True
    reference = getattr(message, "reference", None)
    if len(parts) == 1 and reference is not None and reference.message_id is not None:
        found["reply_to"] = str(reference.message_id)
    found["text"] = text if text_chars is None else _cut(text, text_chars)
    if files:
        found["attachments"] = files
    if embeds:
        found["embeds"] = embeds
    return found


def _line(found: dict[str, Any]) -> str:
    # One JSON object per line: a newline in a message cannot make up another speaker's record,
    # and "\u003c" (still "<" to a JSON reader) cannot close the block around it.
    return json.dumps(found, ensure_ascii=False).replace("<", "\\u003c")


async def recent(
    channel: Any, before: int, bot_id: int, since: int = 0, replied: Any = None
) -> str:
    """The channel's last RECENT_COUNT messages before `before`, oldest first; none up to
    `since` (the member's /reset). `replied`, the message the member answers, is always there,
    however old. "" when the channel cannot be read: the question is still answered."""
    try:
        messages = [
            message
            async for message in channel.history(limit=RECENT_COUNT, before=discord.Object(before))
            if message.id > since
        ]
    except FETCH_ERRORS as error:
        LOGGER.warning("Recent messages unreadable channel=%s: %s", channel.id, error)
        messages = []
    if replied is not None and all(message.id != replied.id for message in messages):
        messages.append(replied)
    lines = []
    for message in sorted(messages, key=lambda m: m.id):
        found = record(message, bot_id, RECENT_TEXT_CHARS)
        if found is not None:
            if replied is not None and message.id == replied.id:
                found["replied_to"] = True
            lines.append(_line(found))
    return "\n".join(lines)


def _matches(read: HistoryRead, message: Any, found: dict[str, Any]) -> bool:
    if read.author:
        author = message.author
        names = (
            author.display_name,
            getattr(author, "name", ""),
            getattr(author, "global_name", ""),
        )
        if read.author != str(author.id) and not any(
            read.author in name.casefold() for name in names if name
        ):
            return False
    if not read.words:
        return True
    said = [found["text"], *found.get("attachments", ())]
    said += [value for embed in found.get("embeds", ()) for value in embed.values()]
    text = "\n".join(said).casefold()
    return any(word in text for word in read.words)


def _result(body: str) -> str:
    return f'<RESULT kind="history" untrusted="true">\n{body}\n</RESULT>'


async def _walk(channel: Any, read: HistoryRead, scan: int) -> AsyncIterator[Any]:
    """At most `scan` messages, the ones that matter most first: a result over its budget drops
    the rest."""
    if read.around is not None:
        near = [m async for m in channel.history(limit=scan, around=discord.Object(read.around))]
        for message in sorted(near, key=lambda m: abs(m.id - read.around)):
            yield message
        return
    span = {
        name: discord.Object(at)
        for name, at in (("before", read.before), ("after", read.after))
        if at is not None
    }
    async for message in channel.history(limit=scan, oldest_first=read.after is not None, **span):
        yield message


async def read_history(
    channel: Any, attributes: str, bot_id: int, config: Config
) -> tuple[str, list[Path]]:
    """Carry out one <history/> in `channel`: the RESULT block, oldest message first, and the
    images it asked for. The caller defangs the block with the other read results."""
    try:
        read = parse(attributes)
    except ValueError as error:
        return _result(f"Not read: {error}."), []
    if channel is None:
        return _result("Not read: there is no channel history here."), []
    filtered = bool(read.author or read.words)
    forward = read.after is not None
    scan = MAX_SCAN if filtered else read.limit
    kept: list[tuple[Any, str]] = []
    looked, used, last, full = 0, 0, None, False
    try:
        async for message in _walk(channel, read, scan):
            found = record(message, bot_id)
            if found is not None and _matches(read, message, found):
                line = _line(found)
                if kept and used + len(line) + 1 > config.link_max_chars:
                    full = True  # `last` is still the message before: the next read starts here
                    break
                kept.append((message, line))
                used += len(line) + 1
            looked, last = looked + 1, message
            if len(kept) >= read.limit:
                full = True
                break
    except FETCH_ERRORS as error:
        LOGGER.warning("History unreadable channel=%s: %s", channel.id, error)
        if last is None:
            return _result("Not read: Discord did not let the Bot read this channel's history."), []
        full = True  # what was read before the failure still counts
    kept.sort(key=lambda pair: pair[0].id)
    lines = [line for _, line in kept] or ["No matching message in the part that was read."]
    if last is not None and read.around is None:
        at = last.created_at.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M")
        if full or looked >= scan:
            onward = "after" if forward else "before"
            lines.append(
                f"[{looked} messages looked at, up to {at}. There may be more: go on with"
                f' {onward}="{last.id}" and the same other attributes.]'
            )
        else:
            lines.append(f"[{looked} messages looked at: everything in that range.]")
    images: list[Path] = []
    if read.images:
        images, failed = await download_images([_parts(message) for message, _ in kept], config)
        if failed:
            lines.append("（有圖片無法下載）")
    LOGGER.info(
        "History read channel=%s looked=%d kept=%d images=%d",
        channel.id,
        looked,
        len(kept),
        len(images),
    )
    return _result("\n".join(lines)), images

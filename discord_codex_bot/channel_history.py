"""What was said in the channel a member asks in: its latest messages go with every question
(RECENT_MESSAGES), and `<history/>` reads anything older, whoever wrote it. `<earlier/>`
(earlier.py) is narrower: one member's own turns with the Bot, checked against their author."""

from __future__ import annotations

import asyncio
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
from .ui import spoken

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
NAME_SECONDS = 3  # for the gateway to say what the server calls someone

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
    before = _position(given["before"]) if "before" in given else None
    if before is not None and after is not None and before <= _position(after):
        raise ValueError("before must be later than after, and a before date leaves that day out")
    return HistoryRead(
        before=before,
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


def _original(message: Any) -> Any:
    """The message a thread was opened on, for the empty one that stands for it in the thread."""
    if getattr(message, "type", None) is discord.MessageType.thread_starter_message:
        resolved = message.reference.resolved if message.reference is not None else None
        if isinstance(resolved, discord.Message):
            return resolved
    return message


def _parts(message: Any) -> tuple[Any, ...]:
    """The message, and what it forwards: a forward has no text of its own."""
    message = _original(message)
    return (message, *(getattr(message, "message_snapshots", None) or ()))


def _cut(text: str, limit: int | None) -> str:
    return text if not limit or len(text) <= limit else text[:limit] + "…[cut]"


def _embed(embed: Any, limit: int | None) -> dict[str, Any]:
    texts = {key: getattr(embed, key, None) for key in ("url", "title", "description")}
    texts["fields"] = "\n".join(f"{f.name}: {f.value}" for f in getattr(embed, "fields", ()))
    return {key: _cut(text, limit) for key, text in texts.items() if text}


def record(message: Any, bot_id: int, brief: bool = False) -> dict[str, Any] | None:
    """One message as the model reads it, long texts cut when `brief`; None for one nobody
    wrote (a join notice, an answer still being thought about)."""
    parts = _parts(message)
    source = parts[0]
    author, said = spoken(source)
    texts = (said, *(p.content or "" for p in parts[1:]))
    content: dict[str, Any] = {
        "text": _cut("\n".join(t.strip() for t in texts if t.strip()), brief and RECENT_TEXT_CHARS),
        "attachments": [a.filename for p in parts for a in p.attachments],
        "embeds": [
            found
            for p in parts
            for e in p.embeds
            if (found := _embed(e, brief and EMBED_TEXT_CHARS))
        ],
        "stickers": [s.name for p in parts for s in getattr(p, "stickers", ())],
    }
    if (poll := getattr(source, "poll", None)) is not None:
        content["poll"] = {"question": poll.question, "answers": [a.text for a in poll.answers]}
    if not any(content.values()):
        if source.is_system() or source.flags.loading:
            return None
        content["unreadable"] = True
    found: dict[str, Any] = {
        "id": str(message.id),
        "time": message.created_at.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M"),
        "author": author.display_name,
        "author_id": str(author.id),
    }
    if author.id == bot_id:
        found["you"] = True
        # A slash command's answer replies to nobody; Discord keeps who used the command.
        if (used := getattr(source, "interaction_metadata", None)) is not None:
            found["asked_by"] = used.user.display_name
    elif author.bot:
        found["bot"] = True
    if len(parts) > 1:
        found["forwarded"] = True
    elif source is message and message.reference is not None and message.reference.message_id:
        found["reply_to"] = str(message.reference.message_id)
    return found | {key: value for key, value in content.items() if value or key == "text"}


async def _members(channel: Any, **query: Any) -> list[Any]:
    """The server's members matching `query`. Messages read back from Discord carry account
    names only; what the server calls someone comes from the gateway. [] when it does not say."""
    try:
        async with asyncio.timeout(NAME_SECONDS):
            return await channel.guild.query_members(limit=100, cache=False, **query)
    except (*FETCH_ERRORS, RuntimeError, discord.ClientException) as error:
        LOGGER.warning("Member names unavailable channel=%s: %r", channel.id, error)
        return []


async def _name(channel: Any, records: list[dict[str, Any]]) -> None:
    """Give each record's author the name the server knows them by."""
    ids = list(dict.fromkeys(int(found["author_id"]) for found in records))
    names = (
        {str(m.id): m.display_name for m in await _members(channel, user_ids=ids)} if ids else {}
    )
    for found in records:
        found["author"] = names.get(found["author_id"], found["author"])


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
    records = []
    for message in sorted(messages, key=lambda m: m.id):
        found = record(message, bot_id, brief=True)
        if found is not None:
            if replied is not None and message.id == replied.id:
                found["replied_to"] = True
            records.append(found)
    await _name(channel, records)
    return "\n".join(map(_line, records))


def _texts(value: Any) -> list[str]:
    """Every text in a record's content, however deep."""
    if isinstance(value, str):
        return [value]
    values = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return [text for inner in values for text in _texts(inner)]


def _matches(read: HistoryRead, named: frozenset[str], message: Any, found: dict[str, Any]) -> bool:
    """`named`: the ids of the members the server knows by `read.author`."""
    if read.author and found["author_id"] not in named | {read.author}:
        author, _ = spoken(_original(message))
        names = (author.display_name, getattr(author, "name", ""))
        if not any(read.author in name.casefold() for name in names if name):
            return False
    if not read.words:
        return True
    said = [found.get(key) for key in ("text", "attachments", "embeds", "stickers", "poll")]
    text = "\n".join(_texts(said)).casefold()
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
    if not hasattr(channel, "history"):  # none, or a forum, which holds threads only
        return _result("Not read: there is no channel history here."), []
    filtered = bool(read.author or read.words)
    forward = read.after is not None
    scan = MAX_SCAN if filtered else read.limit
    named: frozenset[str] = frozenset()
    if read.author and not _MESSAGE_ID.fullmatch(read.author):
        named = frozenset(str(m.id) for m in await _members(channel, query=read.author))
    kept: list[tuple[Any, dict[str, Any]]] = []
    looked, used, last, full = 0, 0, None, False
    try:
        async for message in _walk(channel, read, scan):
            found = record(message, bot_id)
            if found is not None and _matches(read, named, message, found):
                size = len(_line(found)) + 1
                if kept and used + size > config.link_max_chars:
                    full = True  # `last` is still the message before: the next read starts here
                    break
                kept.append((message, found))
                used += size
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
    await _name(channel, [found for _, found in kept])
    lines = [_line(found) for _, found in kept] or [
        "No matching message in the part that was read."
    ]
    if read.around is not None:
        if full and len(kept) < read.limit:
            lines.append("[Only the nearest messages fit in one result.]")
    elif last is not None:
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
        groups = [_parts(message) for message, _ in kept]
        found_images, _ = await download_images(groups, config)
        images = [path for _, _, path in found_images]
        shown = [f"{a.filename} (message {kept[i][0].id})" for i, a, _ in found_images]
        left = sum(len(p.attachments) for parts in groups for p in parts) - len(images)
        note = f"Pictures attached, in this order: {', '.join(shown) or 'none'}."
        if left:
            note += f" {left} other attachments are not: over the limit, or not a picture to show."
        lines.append("[" + note.replace("<", "\\u003c") + "]")
    LOGGER.info(
        "History read channel=%s looked=%d kept=%d images=%d",
        channel.id,
        looked,
        len(kept),
        len(images),
    )
    return _result("\n".join(lines)), images

from __future__ import annotations

import json
import time
from pathlib import Path

from .memory import atomic_write

MAX_MESSAGE_LINKS = 1000


class ThreadStore:
    """Finds the conversation (talks.Talk) that a Discord message continues.

    Two indexes: (guild, channel, user) -> the member's latest conversation there, within the TTL,
    and bot message id -> conversation, so that a reply to an old answer continues that one. Which
    model answers next does not matter here: the Talk knows its threads. Persisted as JSON next to
    the Codex sessions so a container restart keeps the mapping.

    Each entry also names the backend's `thread_id` of the last answer, "" before there is one. A
    thread that the conversation has left (TTL passed, another model answered, `new`/reset) becomes
    a harvest candidate: its transcript is distilled once into the member's long-term memory.
    `harvest_candidates()` lists them, `mark_harvested()` retires them. A member replying to the
    Bot's answer to someone else continues that conversation under their own key, so one thread can
    be a candidate once per member; each harvest takes only that member's turns.
    """

    def __init__(self, path: Path, ttl_seconds: float) -> None:
        self._path = path
        self._ttl = ttl_seconds
        self._by_key: dict[str, dict] = {}
        self._by_message: dict[str, dict] = {}
        self._pending: list[dict[str, str | float]] = []  # key, thread_id, at
        # key -> the newest message id when that member last ran /reset there: <earlier/> reads
        # only answers after it (Discord ids grow with time), keyed and legacy entries alike.
        self._resets: dict[str, int] = {}
        self._load()

    @staticmethod
    def key(guild_id: int | None, channel_id: int | None, user_id: int) -> str:
        return f"{guild_id}:{channel_id}:{user_id}"

    def _live(self, entry: dict, now: float) -> bool:
        return now - float(entry["at"]) <= self._ttl

    def live_entry(self, key: str, now: float | None = None) -> dict | None:
        """The member's latest conversation for `key` while it is still within the TTL."""
        entry = self._by_key.get(key)
        if entry is None or not self._live(entry, time.time() if now is None else now):
            return None
        return dict(entry)

    def find(
        self, key: str, message_id: int | None = None, now: float | None = None
    ) -> dict | None:
        """The entry of the conversation a request continues: that of the answer it replies to,
        else the member's latest one within the TTL. `talk` is missing in an entry from before the
        Bot kept its own record (talks.Talks.adopt reads it then)."""
        replied = self._by_message.get(str(message_id)) if message_id is not None else None
        if replied is not None and (replied.get("talk") or replied.get("thread_id")):
            return dict(replied)
        return self.live_entry(key, now)

    def adopted(self, thread_id: str, talk: str) -> None:
        """Every old entry on `thread_id` belongs to the conversation `talk` now."""
        for entry in (*self._by_key.values(), *self._by_message.values()):
            if thread_id and entry.get("thread_id") == thread_id:
                entry.setdefault("talk", talk)
        self._save()

    def talks(self) -> set[str]:
        """The conversations that a member or a message still leads to."""
        entries = (*self._by_key.values(), *self._by_message.values())
        return {str(entry["talk"]) for entry in entries if entry.get("talk")}

    def conversation_messages(self, key: str, message_id: int | None = None) -> list[int]:
        """The Bot's answer ids for this member in this channel (`key`), oldest first, whatever
        backend, thread or style answered them: Discord keeps the originals across a model
        switch, a fallback or a failed resume, which the backends' own transcripts do not.

        Entries written before answers recorded their key are matched through the threads of
        the conversation `message_id` (or the live one) belongs to, the router's earlier
        threads included; the reader still checks each original question's author and channel.
        """
        keyed = self.keyed_answers(key)
        cutoff = self._resets.get(key, 0)
        entry = self._by_message.get(str(message_id)) if message_id is not None else None
        # An answer that failed has no thread; its conversation is the live one.
        if (
            entry is None
            or not entry.get("thread_id")
            or int(message_id or 0) <= cutoff
            or entry.get("key", key) != key
        ):
            entry = self.live_entry(key)
        threads = (
            {entry["thread_id"], *(entry.get("route") or {}).get("earlier", [])} if entry else set()
        ) - {""}
        legacy = {
            int(mid)
            for mid, linked in self._by_message.items()
            if "key" not in linked and linked.get("thread_id") in threads and int(mid) > cutoff
        }
        return sorted(keyed | legacy)

    def keyed_answers(self, key: str) -> set[int]:
        """Answer ids recorded for `key` since its last /reset: this member in this channel."""
        cutoff = self._resets.get(key, 0)
        return {
            int(mid)
            for mid, linked in self._by_message.items()
            if linked.get("key") == key and int(mid) > cutoff
        }

    def start(self, key: str, talk: str) -> bool:
        """The member's latest conversation is `talk`, from the question on: an answer that is
        cancelled, or cut off by a restart, can be gone on with. Returns whether a thread now
        waits for its harvest."""
        entry, left = self._by_key.get(key), False
        if entry is None or entry.get("talk") != talk:
            left = self._retire(key)
            entry = self._by_key[key] = {"talk": talk, "thread_id": ""}
        entry["at"] = time.time()
        self._save()
        return left

    def remember(self, key: str, talk: str, thread_id: str, message_id: int | None = None) -> bool:
        """An answer of `talk` was sent as `message_id`; `thread_id` is the backend's thread that
        gave it, "" when none did. Returns whether a thread now waits for its harvest."""
        left = self.start(key, talk)
        entry = self._by_key[key]
        if thread_id:
            if entry["thread_id"] != thread_id:
                left |= self._retire(key)
            entry["thread_id"], entry["used"] = thread_id, entry["at"]
            # A thread continued after it was harvested has new content; it will be harvested
            # again once it is left. Consolidation merges dupes.
            entry.pop("harvested", None)
        if message_id is not None:
            self._link(message_id, {"key": key, "talk": talk, "thread_id": thread_id})
        self._save()
        return left

    @staticmethod
    def _used(entry: dict) -> float:
        """When its thread last answered; `at` is the member's latest question."""
        return float(entry.get("used", entry["at"]))

    def _retire(self, key: str) -> bool:
        """The thread that `key` leaves now waits for its harvest, unless it had one."""
        entry = self._by_key.get(key)
        if not entry or not entry["thread_id"] or entry.get("harvested"):
            return False
        self._pending.append(
            {"key": key, "thread_id": str(entry["thread_id"]), "at": self._used(entry)}
        )
        return True

    def _link(self, message_id: int, entry: dict) -> None:
        self._by_message[str(message_id)] = entry
        while len(self._by_message) > MAX_MESSAGE_LINKS:
            del self._by_message[next(iter(self._by_message))]

    def reset_at(self, key: str) -> int:
        """The message id up to which that member's /reset cleared the channel; 0 for never."""
        return self._resets.get(key, 0)

    def forget(self, key: str, at: int = 0) -> bool:
        # /reset clears the context <earlier/> and RECENT_MESSAGES read too: every answer recorded
        # so far, with or without a key, and every message up to the command (`at`, its id) falls
        # behind the cutoff.
        known = [at, *(int(mid) for mid in self._by_message)]
        self._resets[key] = max([self._resets.get(key, 0), *known])
        self._retire(key)
        known_here = self._by_key.pop(key, None) is not None
        self._save()
        return known_here

    # ----- harvest ---------------------------------------------------------------------------

    def harvest_candidates(self, now: float | None = None) -> list[tuple[str, str]]:
        """(key, thread_id) for every thread whose conversation is over or went on in another
        one, and that was not harvested."""
        current = time.time() if now is None else now
        found = [(p["key"], p["thread_id"]) for p in self._pending]
        for key, entry in self._by_key.items():
            waits = entry["thread_id"] and not entry.get("harvested")
            if waits and not self._live(entry, current):
                found.append((key, str(entry["thread_id"])))
        seen: set[tuple[str, str]] = set()
        return [c for c in found if not (c in seen or seen.add(c))]

    def last_active(self, key: str, thread_id: str) -> float | None:
        """When `key` last used `thread_id` (its last remembered turn); None when the store no
        longer knows, or the thread was retired before this was recorded (2026-10-07). A thread
        taken up again and retired twice is pending twice: the latest time counts (Codex on
        PR #39)."""
        times = [
            float(pending["at"])
            for pending in self._pending
            if (pending["key"], pending["thread_id"]) == (key, thread_id) and "at" in pending
        ]
        entry = self._by_key.get(key)
        if entry is not None and entry["thread_id"] == thread_id:
            times.append(self._used(entry))
        return max(times, default=None)

    def keys_for(self, thread_id: str) -> set[str]:
        """Every conversation key the store still links to `thread_id` (current or pending);
        more than one member means a shared reply thread."""
        keys = {key for key, entry in self._by_key.items() if entry["thread_id"] == thread_id}
        return keys | {p["key"] for p in self._pending if p["thread_id"] == thread_id}

    def recent(self, since: float) -> list[tuple[str, str, float]]:
        """(key, thread_id, last used) of each conversation's latest thread used since `since`;
        the weekly digest adds these to the harvest ledger, which only has retired threads."""
        return [
            (key, str(entry["thread_id"]), self._used(entry))
            for key, entry in self._by_key.items()
            if entry["thread_id"] and self._used(entry) >= since
        ]

    def mark_harvested(self, thread_id: str, key: str | None = None) -> None:
        """Retire `thread_id` for `key` only (another member on the same thread still has their
        own harvest to come), or for every key when none is given."""
        self._pending = [
            p
            for p in self._pending
            if not (p["thread_id"] == thread_id and key in (None, p["key"]))
        ]
        for entry_key, entry in self._by_key.items():
            if entry["thread_id"] == thread_id and key in (None, entry_key):
                entry["harvested"] = True
        self._save()

    # ----- persistence -----------------------------------------------------------------------

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text("utf-8"))
        except (OSError, ValueError):
            return
        self._by_key = dict(data.get("by_key", {}))
        self._by_message = {  # the oldest entries are plain thread ids
            k: v if isinstance(v, dict) else {"thread_id": str(v)}
            for k, v in data.get("by_message", {}).items()
        }
        self._pending = list(data.get("pending", []))
        self._resets = {
            str(k): int(v) for k, v in data.get("resets", {}).items() if str(v).isdigit()
        }

    def _save(self) -> None:
        # Expired entries stay until harvested so their transcript can still be distilled.
        payload = {
            "by_key": self._by_key,
            "by_message": self._by_message,
            "pending": self._pending,
            "resets": self._resets,
        }
        try:
            atomic_write(self._path, json.dumps(payload))
        except OSError:
            pass

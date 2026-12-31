"""The Bot's own record of each conversation, whichever models answered it.

A backend keeps a conversation in a thread that no other backend can read. So the Bot writes down
every turn itself: the question, the steps the model took with their results, and the answer. The
backends' threads are only a cache of it: a thread is resumed where there is one, and gets the
turns that it has not seen as text (`history`). A new thread gets all of them. That one rule covers
a switch by the member, by the router or by a failure, and the way back.

One JSON file per conversation, written at every step, so an answer that failed, was cancelled or
was cut off by a restart is still there for the next message.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from weakref import WeakValueDictionary

from .backends import current
from .computer import middle_out
from .config import Config
from .harvest import transcript_turns
from .memory import atomic_write

LOGGER = logging.getLogger(__name__)
TALK_ID = re.compile(r"[0-9a-f]{16}")
STEP_CHARS = 4_000  # kept of what a step said, and of what it got back
MATERIAL_CHARS = 12_000  # kept of the pages and documents that came with a question
QUOTED_CHARS = 2_000
MAX_STEPS = 50  # of one turn, the latest
MAX_TURNS = 200  # of one conversation, the latest
TURNS_WITH_STEPS = 10  # older turns keep the question and the answer only
PRUNE_SECONDS = 86_400


@dataclass
class Step:
    said: str  # the model's request; "" for what came with the question
    got: str

    def gets(self, got: str, chars: int = STEP_CHARS) -> None:
        self.got = middle_out(got, chars)


@dataclass
class Turn:
    asked: str
    speaker: int | None = None  # Discord user id
    quoted: str = ""  # the message the member replied to
    given: list[str] = field(default_factory=list)  # names of the files the member attached
    steps: list[Step] = field(default_factory=list)
    left_out: int = 0  # steps that are no longer in `steps`
    answer: str | None = None  # None: still being answered; "": broken off
    sent: list[str] = field(default_factory=list)  # names of the files the member got
    held: list[str] = field(default_factory=list)  # the threads that have seen this turn whole

    def add(self, said: str, got: str, chars: int = STEP_CHARS) -> Step:
        step = Step(middle_out(said, STEP_CHARS), middle_out(got, chars))
        self.steps.append(step)
        self.trim(MAX_STEPS)
        return step

    def trim(self, steps: int) -> None:
        extra = len(self.steps) - steps
        if extra > 0:
            del self.steps[:extra]
            self.left_out += extra


@dataclass
class Thread:
    id: str
    plain: bool  # the persona-free workspace
    version: str  # of the instruction files, which a backend loads when the thread starts


@dataclass(eq=False)
class Talk:
    id: str
    threads: dict[str, Thread] = field(default_factory=dict)  # by model, "<backend>:<family>"
    turns: list[Turn] = field(default_factory=list)
    route: dict | None = None  # where the router has it (routing.Route)

    def thread(self, model: str, plain: bool, version: str) -> str:
        """The thread to resume on `model`, or "". One that was started with another persona or
        other instructions keeps those, so it is not resumed."""
        found = self.threads.get(model)
        return found.id if found and (found.plain, found.version) == (plain, version) else ""

    def drop(self, thread_id: str) -> None:
        self.threads = {m: t for m, t in self.threads.items() if t.id != thread_id}

    def unseen(self, thread_id: str, before: Turn) -> list[Turn]:
        """The turns up to `before` that `thread_id` does not hold; all of them for ""."""
        at = next(n for n, turn in enumerate(self.turns) if turn is before)
        return [t for t in self.turns[:at] if not thread_id or thread_id not in t.held]

    def overtaken(self, thread_id: str, turns: Sequence[Turn]) -> int:
        """How many of `turns` came before something that `thread_id` holds already: turns that
        did not fit in an earlier request, or that were still being answered then."""
        latest = max((n for n, t in enumerate(self.turns) if thread_id in t.held), default=-1)
        before = {id(turn) for turn in self.turns[: latest + 1]}
        return sum(id(turn) in before for turn in turns)

    def finish(
        self, turn: Turn, answer: str, model: str, thread: Thread, told: Sequence[Turn]
    ) -> None:
        """`turn` was answered in `thread`, which was given the turns in `told` whole."""
        turn.answer = answer
        if not thread.id:
            return
        self.threads[model] = thread
        for seen in (*told, turn):
            if thread.id not in seen.held:
                seen.held.append(thread.id)


class Talks:
    """The conversations on disk. Two answers of one conversation share one Talk, so neither
    writes over what the other has added."""

    def __init__(self, directory: Path, version: str = "") -> None:
        self.directory = directory
        self.version = version  # of the instruction files now
        self._open: WeakValueDictionary[str, Talk] = WeakValueDictionary()
        self._pruned = 0.0

    def new(self) -> Talk:
        talk = Talk(uuid.uuid4().hex[:16])
        self._open[talk.id] = talk
        return talk

    def open(self, talk_id: str) -> Talk | None:
        if (talk := self._open.get(talk_id)) is not None:
            return talk
        if not TALK_ID.fullmatch(talk_id):
            return None
        try:
            talk = _parsed(json.loads((self.directory / f"{talk_id}.json").read_text("utf-8")))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            LOGGER.exception("Conversation %s unreadable", talk_id)
            return None
        self._open[talk_id] = talk
        return talk

    def adopt(self, config: Config, entry: dict) -> Talk:
        """A conversation from before this record (a ThreadStore entry without one), read once
        from the backends' transcripts."""
        talk = self.new()
        thread_id = str(entry.get("thread_id") or "")
        earlier = (entry.get("route") or {}).get("earlier") or []
        for source in (*map(str, earlier), thread_id):
            for said in transcript_turns(config, source) if source else ():
                if said.role == "user":
                    talk.turns.append(Turn(said.text, said.speaker, answer="", held=[thread_id]))
                elif talk.turns:
                    talk.turns[-1].answer = said.text  # the last one: before it are requests
        if thread_id and entry.get("model") and entry.get("plain") is not None:
            thread = Thread(thread_id, bool(entry["plain"]), str(entry.get("version", "")))
            talk.threads[current(str(entry["model"]))] = thread
        talk.route = entry.get("route")
        return talk

    def save(self, talk: Talk) -> None:
        del talk.turns[:-MAX_TURNS]
        for turn in talk.turns[:-TURNS_WITH_STEPS]:
            turn.trim(0)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            atomic_write(
                self.directory / f"{talk.id}.json", json.dumps(asdict(talk), ensure_ascii=False)
            )
        except OSError:  # the answer matters more than its record
            LOGGER.exception("Conversation %s not saved", talk.id)

    def prune(self, linked: Collection[str]) -> None:
        """Once a day, deletes the conversations that no message or member leads to any more."""
        now = time.time()
        if now - self._pruned < PRUNE_SECONDS:
            return
        self._pruned = now
        for path in self.directory.glob("*.json"):
            try:
                if (
                    path.stem not in linked
                    and path.stem not in self._open
                    and now - path.stat().st_mtime > PRUNE_SECONDS
                ):
                    path.unlink()
            except OSError:
                LOGGER.exception("Old conversation %s not deleted", path.name)


def _parsed(data: dict) -> Talk:
    turns = [Turn(**{**t, "steps": [Step(**s) for s in t["steps"]]}) for t in data["turns"]]
    for turn in turns:
        turn.answer = turn.answer or ""  # nothing answers it now: the Bot was restarted
    threads = {current(model): Thread(**t) for model, t in data["threads"].items()}
    return Talk(str(data["id"]), threads, turns, data.get("route"))


# ---- as text for a model -------------------------------------------------------------------------
def step_text(said: str, got: str) -> str:
    return f"<YOUR_STEP>\n{said}\n</YOUR_STEP>\n{got}" if said else got


def fitting(turns: Sequence[Turn], budget: int) -> Sequence[Turn]:
    """The turns that `history` has room for: the latest ones."""
    return turns[len(turns) - len(_kept(turns, budget)[0]) :]


def _kept(turns: Sequence[Turn], budget: int) -> tuple[list[tuple[Turn, str, str]], int]:
    """Every question with its answer that fits, from the latest back, and the room left."""
    kept: list[tuple[Turn, str, str]] = []
    room = budget
    for turn in reversed(turns):
        asked, answered = _asked(turn), _answered(turn)
        size = len(asked) + len(answered)
        if size > room:
            if kept:
                break
            asked, answered = middle_out(asked, room // 2), middle_out(answered, room // 2)
            size = room
        kept.append((turn, asked, answered))
        room -= size
    return kept, room


def history(turns: Sequence[Turn], budget: int, overtaken: int = 0) -> str:
    """The turns within `budget` characters: first every question with its answer, from the latest
    back, then the steps in the room that is left. The first `overtaken` of them came before
    something that the reader knows already (Talk.overtaken), and it is told so."""
    kept, room = _kept(turns, budget)
    parts: list[str] = []
    for turn, asked, answered in kept:
        steps: list[str] = []
        for step in reversed(turn.steps):
            text = step_text(step.said, step.got)
            if len(text) > room:
                room = 0
                break
            steps.insert(0, text)
            room -= len(text)
        missing = turn.left_out + len(turn.steps) - len(steps)
        if missing:
            steps.insert(0, f"({missing} earlier steps of this answer are left out here.)")
        parts.insert(0, "\n".join((asked, "[前輩]", *steps, answered)))
    overtaken -= len(turns) - len(kept)
    if overtaken > 0:
        if overtaken < len(parts):
            parts.insert(overtaken, "(The turns below came after what you know already.)")
        parts.insert(0, "(The turns below came before the last ones that you know already.)")
    if len(kept) < len(turns):
        parts.insert(0, f"({len(turns) - len(kept)} earlier turns are left out here.)")
    return "\n\n".join(parts)


def _asked(turn: Turn) -> str:
    who = "[成員]" if turn.speaker is None else f"[成員 {turn.speaker}]"
    notes = [f"(Attached: {'、'.join(turn.given)})"] if turn.given else []
    if turn.quoted:
        notes.append(f"(In reply to: {turn.quoted})")
    return "\n".join((who, *notes, turn.asked))


def _answered(turn: Turn) -> str:
    if turn.answer is None:
        return "(This turn is still being answered.)"
    files = f"\n(Files sent with it: {'、'.join(turn.sent)})" if turn.sent else ""
    return (turn.answer or "(This answer was broken off: the member did not get it.)") + files

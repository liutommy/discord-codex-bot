import json
import time
from pathlib import Path

from discord_codex_bot.codex import _arguments
from discord_codex_bot.config import Config
from discord_codex_bot.threads import ThreadStore


def _talk(store: ThreadStore, key: str, message_id: int | None = None, **kw) -> str:
    return (store.find(key, message_id, **kw) or {}).get("talk", "")


def test_a_conversation_is_found_within_the_ttl_and_after_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "threads.json"
    store = ThreadStore(path, ttl_seconds=60)
    key = ThreadStore.key(1, 2, 3)
    assert store.find(key) is None

    store.remember(key, "talk-a", "thread-a", message_id=99)
    assert _talk(store, key) == "talk-a"
    assert _talk(ThreadStore(path, ttl_seconds=60), key) == "talk-a"

    late = time.time() + 61
    assert store.find(key, now=late) is None
    assert _talk(store, key, 99, now=late) == "talk-a"  # a reply finds it however old it is
    assert store.forget(key)
    assert not store.forget(key)
    assert store.find(key) is None


def test_a_reply_goes_on_with_the_conversation_of_that_answer(tmp_path: Path) -> None:
    """Whichever model gave the answer and whichever is chosen now."""
    store = ThreadStore(tmp_path / "threads.json", ttl_seconds=60)
    key, other = ThreadStore.key(1, 2, 3), ThreadStore.key(1, 2, 4)
    store.remember(key, "talk-a", "agy-a", 10)
    store.remember(key, "talk-b", "codex-b", 20)
    assert _talk(store, key) == "talk-b"
    assert _talk(store, key, 10) == "talk-a"
    assert _talk(store, other, 10) == "talk-a"  # another member's reply to it as well
    assert _talk(store, key, 77) == "talk-b"  # not an answer the store knows: the latest one


def test_a_question_links_its_conversation_before_there_is_an_answer(tmp_path: Path) -> None:
    path = tmp_path / "threads.json"
    store = ThreadStore(path, ttl_seconds=60)
    key = ThreadStore.key(1, 2, 3)
    assert not store.start(key, "talk-a")
    assert _talk(ThreadStore(path, ttl_seconds=60), key) == "talk-a"
    assert store.harvest_candidates(now=time.time() + 61) == []  # nothing in it to distil
    assert store.recent(0) == []
    # An answer that failed has no thread; the conversation keeps the one it had.
    store.remember(key, "talk-a", "thread-a", 10)
    store.remember(key, "talk-a", "", 11)
    assert store.live_entry(key)["thread_id"] == "thread-a"
    assert _talk(store, key, 11) == "talk-a"


def test_answers_are_listed_across_a_switch_and_a_reload(tmp_path: Path) -> None:
    path = tmp_path / "threads.json"
    store = ThreadStore(path, ttl_seconds=60)
    key = ThreadStore.key(1, 2, 3)
    store.remember(key, "talk-a", "agy-a", 10)
    store.remember(key, "talk-a", "codex-b", 20)
    store.remember(ThreadStore.key(1, 9, 3), "talk-a", "codex-b", 30)
    store.remember(ThreadStore.key(1, 2, 4), "talk-a", "codex-b", 40)
    reloaded = ThreadStore(path, ttl_seconds=60)
    assert reloaded.conversation_messages(key) == [10, 20]
    # Every answer to this member in this channel counts, whatever conversation; other
    # members (40) and channels (30) never do.
    store.remember(key, "talk-b", "unrelated", 50)
    assert store.conversation_messages(key) == [10, 20, 50]
    assert store.conversation_messages(key, 20) == [10, 20, 50]
    # /reset: the answers before it are no longer this member's context.
    store.forget(key)
    assert store.conversation_messages(key) == []
    assert ThreadStore(path, ttl_seconds=60).conversation_messages(key) == []


def test_answers_without_a_thread_are_listed_and_a_reset_hides_them(tmp_path: Path) -> None:
    path = tmp_path / "threads.json"
    store = ThreadStore(path, ttl_seconds=60)
    key = ThreadStore.key(1, 2, 3)
    store.remember(key, "talk-a", "codex-a", 10)
    store.remember(key, "talk-a", "", 11)  # it failed: still a turn to read
    assert store.conversation_messages(key) == [10, 11]
    # A reply to it finds the conversation's legacy entries through the live one.
    store._by_message["9"] = {"thread_id": "codex-a"}
    assert store.conversation_messages(key, 11) == [9, 10, 11]
    # After /reset neither the latest conversation nor a reply to an old answer reads them.
    store.forget(key)
    assert store.conversation_messages(key) == []
    assert store.conversation_messages(key, 10) == []
    store.remember(key, "talk-b", "codex-b", 12)
    assert ThreadStore(path, ttl_seconds=60).conversation_messages(key, 10) == [12]


def test_reset_also_hides_answers_recorded_before_keys(tmp_path: Path) -> None:
    """An answer written before answers carried their key (legacy) cannot come back through a
    reply after /reset either: the reset is a cutoff on answer ids."""
    path = tmp_path / "threads.json"
    store = ThreadStore(path, ttl_seconds=60)
    key = ThreadStore.key(1, 2, 3)
    store.remember(key, "talk-a", "old", 10)
    del store._by_message["10"]["key"]  # as written before this change
    store.remember(key, "talk-a", "old", 11)
    assert store.conversation_messages(key, 10) == [10, 11]
    store.forget(key)
    assert store.conversation_messages(key, 10) == []
    assert ThreadStore(path, ttl_seconds=60).conversation_messages(key, 10) == []


def test_entries_from_before_the_record_are_adopted_together(tmp_path: Path) -> None:
    path = tmp_path / "threads.json"
    at = time.time()
    old = {"thread_id": "old", "at": at, "version": "v1", "plain": False, "model": "codex:x"}
    data = {
        "by_key": {"1:2:3": old, "1:2:4": {**old, "thread_id": "other"}},
        "by_message": {"5": "old", "6": {"thread_id": "old", "key": "1:2:3"}, "7": "other"},
        "pending": [],
    }
    path.write_text(json.dumps(data), "utf-8")
    store = ThreadStore(path, ttl_seconds=600)
    assert store.find("1:2:3") == old
    assert store.find("1:2:3", 5) == {"thread_id": "old"}
    assert store.talks() == set()

    store.adopted("old", "talk-a")
    reloaded = ThreadStore(path, ttl_seconds=600)
    assert [_talk(reloaded, "1:2:3", n) for n in (None, 5, 6)] == ["talk-a"] * 3
    assert _talk(reloaded, "1:2:4") == "" and _talk(reloaded, "1:2:4", 7) == ""
    assert reloaded.talks() == {"talk-a"}


def test_resume_arguments_target_the_stored_thread(config: Config) -> None:
    args = _arguments(config, resume="thread-a")
    assert args[:3] == ("exec", "resume", "thread-a")
    assert "--color" not in args and "--cd" not in args
    assert args[-2:] == ("--", "-")
    fresh = _arguments(config)
    assert fresh[:2] == ("exec", "--model")
    assert "--cd" in fresh


def test_persona_opt_out_switches_to_the_persona_free_workspace(config: Config) -> None:
    assert "/workspace" in _arguments(config)
    assert "/workspace-plain" in _arguments(config, plain=True)
    assert "--cd" not in _arguments(config, resume="t", plain=True)  # resumed threads keep cwd


def test_a_thread_waits_for_its_harvest_once_it_is_left(tmp_path: Path) -> None:
    store = ThreadStore(tmp_path / "threads.json", ttl_seconds=60)
    key = ThreadStore.key(1, 2, 3)
    assert not store.remember(key, "talk", "a")
    store.mark_harvested("a")
    assert not store.remember(key, "talk", "a")  # continued after its harvest: eligible again
    assert store.harvest_candidates(now=time.time() + 61) == [(key, "a")]
    assert store.remember(key, "talk", "b")  # another model answers in the same conversation
    assert store.harvest_candidates() == [(key, "a")]
    assert store.start(key, "talk-2")  # and another conversation
    assert store.harvest_candidates() == [(key, "a"), (key, "b")]
    assert not store.start(key, "talk-2")


def test_message_links_are_capped(tmp_path: Path, monkeypatch) -> None:
    from discord_codex_bot import threads

    monkeypatch.setattr(threads, "MAX_MESSAGE_LINKS", 2)
    store = ThreadStore(tmp_path / "t.json", ttl_seconds=600)
    key = ThreadStore.key(1, 2, 3)
    for message_id in (10, 11, 12):
        store.remember(key, f"talk-{message_id}", f"thread-{message_id}", message_id)
    assert _talk(store, key, 10) == "talk-12"  # oldest link evicted: the latest conversation
    assert _talk(store, key, 11) == "talk-11"
    assert store.talks() == {"talk-11", "talk-12"}
    assert store.harvest_candidates() == [(key, "thread-10"), (key, "thread-11")]


def test_store_survives_corrupt_or_unwritable_file(tmp_path: Path) -> None:
    path = tmp_path / "t.json"
    path.write_text("{not json", "utf-8")
    store = ThreadStore(path, ttl_seconds=600)
    assert store.find("1:2:3") is None and store.harvest_candidates() == []
    (tmp_path / "file").write_text("", "utf-8")
    unwritable = ThreadStore(tmp_path / "file" / "t.json", ttl_seconds=600)
    unwritable.remember("1:2:3", "talk", "a", message_id=1)  # OSError swallowed
    assert _talk(unwritable, "1:2:3") == "talk"


def test_store_replaces_its_file_whole(tmp_path: Path, monkeypatch) -> None:
    """A save that fails midway leaves the previous file and no scratch file behind."""
    from discord_codex_bot import memory

    path = tmp_path / "t.json"
    store = ThreadStore(path, ttl_seconds=600)
    store.remember("1:2:3", "talk", "a", message_id=1)
    before = path.read_text("utf-8")

    def interrupted(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(memory.os, "replace", interrupted)
    store.forget("1:2:3")
    assert path.read_text("utf-8") == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["t.json"]


def test_reset_of_an_expired_thread_is_harvested_once(tmp_path: Path) -> None:
    store = ThreadStore(tmp_path / "t.json", ttl_seconds=60)
    key = ThreadStore.key(1, 2, 3)
    store.remember(key, "talk", "a")
    later = time.time() + 61
    assert store.harvest_candidates(now=later) == [(key, "a")]
    assert store.forget(key)  # pending and by_key both name "a": listed once
    assert store.harvest_candidates(now=later) == [(key, "a")]


def test_live_entry_returns_the_record_only_while_live(tmp_path: Path) -> None:
    store = ThreadStore(tmp_path / "t.json", ttl_seconds=100)
    key = ThreadStore.key(1, 2, 3)
    assert store.live_entry(key) is None
    store.remember(key, "talk", "t1")
    entry = store.live_entry(key)
    assert entry["thread_id"] == "t1" and entry["talk"] == "talk" and "at" in entry
    assert store.live_entry(key, now=entry["at"] + 101) is None  # past the TTL


def test_a_shared_reply_thread_is_harvested_once_per_member(tmp_path: Path) -> None:
    # Member B replying to the Bot's answer to A continues A's thread (kept on purpose). Each of
    # them harvests it once, for their own turns; one harvest must not retire the other's
    # (Codex on PR #13).
    store = ThreadStore(tmp_path / "t.json", ttl_seconds=60)
    a, b = ThreadStore.key(1, 2, 3), ThreadStore.key(1, 2, 4)
    store.remember(a, "talk", "T")
    store.remember(b, "talk", "T")
    later = time.time() + 61
    assert store.harvest_candidates(now=later) == [(a, "T"), (b, "T")]
    assert store.keys_for("T") == {a, b}
    store.mark_harvested("T", a)
    assert store.harvest_candidates(now=later) == [(b, "T")]
    store.mark_harvested("T", b)
    assert store.harvest_candidates(now=later) == []

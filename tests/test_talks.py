"""The Bot's own record of a conversation: what each model is given when it takes over."""

import asyncio
import json
import time
from dataclasses import replace

import pytest

from discord_codex_bot import bot as bot_module
from discord_codex_bot import talks
from discord_codex_bot.backends import BackendUnavailable, ThreadLost
from discord_codex_bot.bot import DiscordCodexClient
from discord_codex_bot.codex import CodexResult, _prompt
from discord_codex_bot.harvest import Turn as Said
from discord_codex_bot.routing import Verdict
from discord_codex_bot.talks import Step, Talk, Talks, Thread, Turn, history
from discord_codex_bot.threads import ThreadStore

GUILD, CHANNEL, USER = 111111111111111111, 222222222222222222, 5
KEY = ThreadStore.key(GUILD, CHANNEL, USER)
CODEX, AGY = "codex:gpt-5.6-luna", "agy:gemini-helium"


class Model:
    """A backend that keeps its threads as the real ones do: it knows what it was shown in a
    thread and nothing else. It answers with the next of `replies` ("好" when they are used up);
    an exception among them is raised."""

    def __init__(self, name: str) -> None:
        self.name, self.replies = name, []
        self.threads: dict[str, str] = {}  # id -> everything that was shown and said there
        self.shown: list[str] = []  # each call's prompt
        self.resumed: list[str] = []

    async def __call__(self, text, config, *args, resume="", raw=False, **kw) -> CodexResult:
        if resume and resume not in self.threads:
            raise ThreadLost(resume)
        prompt = text
        if not raw:
            prompt = _prompt(text, history=kw.get("history", ""), work=kw.get("work", ""))
        self.shown.append(prompt)
        self.resumed.append(resume)
        reply = self.replies.pop(0) if self.replies else "好"
        if isinstance(reply, Exception):
            raise reply
        thread_id = resume or f"{self.name}-{len(self.threads) + 1}"
        self.threads[thread_id] = f"{self.threads.get(thread_id, '')}\n{prompt}\n{reply}"
        return CodexResult(reply, thread_id=thread_id)

    @property
    def knows(self) -> str:
        """What the thread of its last answer holds."""
        return list(self.threads.values())[-1]


@pytest.fixture
def models(monkeypatch) -> dict[str, Model]:
    found = {"codex": Model("codex"), "agy": Model("agy"), "grok": Model("gk")}
    monkeypatch.setattr(bot_module, "run_codex", found["codex"])
    monkeypatch.setattr(bot_module, "run_agy", found["agy"])
    monkeypatch.setattr(bot_module.grok, "run_grok", found["grok"])
    monkeypatch.setattr(bot_module, "read_rate_limits", lambda config: None)
    return found


@pytest.fixture
def client(config, tmp_path, models) -> DiscordCodexClient:
    config = replace(
        config,
        codex_home=tmp_path / "codex",
        permanent_memory_dir=tmp_path / "perm",
        model_chain=("codex", "agy:gemini-helium|medium"),
    )
    return DiscordCodexClient(config)


async def say(client, text: str, message_id=None, replied_to=None, new_at=0) -> str:
    """A member's message, as the entry points carry it out."""
    talk = await client._talk(KEY, replied_to, new_at)
    plan = await client._route(talk, GUILD, USER, text, [])
    result = await client._answer(
        text, [], GUILD, USER, channel_id=CHANNEL, talk=talk, plan=plan, replied_to=replied_to
    )
    client._remember(KEY, talk, result.thread_id, message_id)
    return result.text


def choose(client, model: str) -> None:
    client.memory.set_model(GUILD, USER, model)


# ---------------------------------------------------------------------------- who takes over


async def test_a_member_who_switches_and_switches_back(client, models) -> None:
    codex, agy = models["codex"], models["agy"]
    codex.replies, agy.replies = ["記住 41", "知道 73"], ["記住 73"]
    choose(client, CODEX)
    await say(client, "甲數是 41")
    choose(client, AGY)
    await say(client, "乙數是 73")
    assert "甲數是 41" in agy.shown[0] and "記住 41" in agy.shown[0]
    choose(client, CODEX)
    await say(client, "兩個數是什麼")
    # Its own thread, with only the turn it missed.
    assert codex.resumed == ["", "codex-1"]
    assert "乙數是 73" in codex.shown[1] and "甲數是 41" not in codex.shown[1]
    await say(client, "再一次")
    assert "乙數是 73" not in codex.shown[2]
    choose(client, AGY)
    await say(client, "你也說")
    assert agy.resumed == ["", "agy-1"] and "甲數是 41" not in agy.shown[1]
    assert "兩個數是什麼" in agy.shown[1] and "再一次" in agy.shown[1]


async def test_the_bots_choice_and_the_members_own_go_on_with_one_conversation(
    client, models, monkeypatch, tmp_path
) -> None:
    routed = DiscordCodexClient(replace(client.config, jev_enabled=True))

    async def judge(*args):
        return Verdict("ok", "code", 7.0, 0.9, 1.0, 1)

    monkeypatch.setattr(bot_module.routing, "judge", judge)
    await say(routed, "寫個爬蟲")  # to the table's Codex cell
    choose(routed, AGY)
    await say(routed, "改成非同步")
    assert "寫個爬蟲" in models["agy"].shown[0]
    routed.memory.clear_model(GUILD, USER)
    await say(routed, "加上重試")
    assert models["codex"].resumed[-1] == "codex-1" and "改成非同步" in models["codex"].shown[-1]
    assert "寫個爬蟲" not in models["codex"].shown[-1]


async def test_a_reply_to_another_models_old_answer(client, models) -> None:
    choose(client, CODEX)
    await say(client, "貓的事", message_id=10)
    await say(client, "狗的事", message_id=20, new_at=15)
    choose(client, AGY)
    await say(client, "說下去", message_id=30, replied_to=10)
    assert "貓的事" in models["agy"].shown[0] and "狗的事" not in models["agy"].shown[0]
    await say(client, "再說")  # and that is the conversation the member is in now
    assert models["agy"].resumed == ["", "agy-1"]


async def test_turns_without_room_are_told_with_the_next_request(client, models) -> None:
    client.config = replace(client.config, grok_history_chars=1_500)
    choose(client, CODEX)
    await say(client, "舊題" + "x" * 1_000)
    await say(client, "新題" + "y" * 1_000)
    choose(client, AGY)
    agy = models["agy"]
    await say(client, "三")
    assert "新題" in agy.shown[0] and "舊題" not in agy.shown[0]
    assert "(1 earlier turns are left out here.)" in agy.shown[0]
    await say(client, "四")
    assert agy.resumed[1] and "舊題" in agy.shown[1] and "新題" not in agy.shown[1]
    await say(client, "五")
    assert "舊題" not in agy.shown[2]  # once is enough


async def test_a_lost_thread_starts_again_with_the_whole_conversation(client, models) -> None:
    codex = models["codex"]
    choose(client, CODEX)
    await say(client, "暗號是薄荷")
    codex.threads.clear()
    codex.replies = ["是薄荷"]
    assert await say(client, "暗號是什麼") == "是薄荷"
    assert codex.resumed == ["", ""] and "暗號是薄荷" in codex.shown[1]
    await say(client, "謝謝")
    assert codex.resumed[-1] == "codex-1"


async def test_a_thread_lost_between_two_steps_keeps_the_question_and_the_steps(
    client, models
) -> None:
    client.memory.add("guild", GUILD, None, "飲料", "週五聚會喝綠茶")
    codex = models["codex"]
    choose(client, CODEX)
    await say(client, "早安")
    codex.replies = ['<search scope="guild" query="綠茶"/>', "綠茶"]
    call = codex.__call__

    async def losing(text, config, *args, raw=False, **kw):
        if raw:
            codex.threads.clear()
        return await call(text, config, *args, raw=raw, **kw)

    bot_module.run_codex = losing  # restored by the `models` fixture's monkeypatch
    assert await say(client, "週五喝什麼") == "綠茶"
    last = codex.shown[-1]
    assert "早安" in last and "週五喝什麼" in last  # the conversation and the question
    assert '<search scope="guild" query="綠茶"/>' in last and "週五聚會喝綠茶" in last


async def test_an_answer_that_failed_is_gone_on_with(client, models) -> None:
    """No spare: the member's own agy is the end of the chain."""
    client.memory.add("guild", GUILD, None, "飲料", "週五聚會喝綠茶")
    agy = models["agy"]
    choose(client, AGY)
    agy.replies = ['<search scope="guild" query="綠茶"/>', BackendUnavailable("out")]
    assert "失敗" in await say(client, "查週五喝什麼，再寫成公告")
    await say(client, "繼續")
    last = agy.shown[-1]
    assert "查週五喝什麼，再寫成公告" in last and "週五聚會喝綠茶" in last
    assert "broken off" in last.split("<EARLIER_CONVERSATION>\n")[1]


async def test_a_cancelled_answer_and_a_restart_keep_the_steps(client, models) -> None:
    client.memory.add("guild", GUILD, None, "飲料", "週五聚會喝綠茶")
    codex = models["codex"]
    choose(client, CODEX)
    waiting = asyncio.Event()

    async def hanging(text, config, *args, raw=False, **kw):
        if raw:
            waiting.set()
            await asyncio.sleep(60)
        return CodexResult('<search scope="guild" query="綠茶"/>', thread_id="codex-x")

    bot_module.run_codex = hanging  # restored by the `models` fixture's monkeypatch
    task = asyncio.create_task(say(client, "查週五喝什麼"))
    await waiting.wait()
    # A Bot that dies now has the step on disk.
    copy = Talks(client.talks.directory).open(client.threads.live_entry(KEY)["talk"])
    assert copy.turns[0].answer == "" and "週五聚會喝綠茶" in copy.turns[0].steps[0].got
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    bot_module.run_codex = codex
    again = DiscordCodexClient(client.config)
    await say(again, "繼續")
    assert "查週五喝什麼" in codex.shown[0] and "週五聚會喝綠茶" in codex.shown[0]


async def test_starting_over_leaves_everything_behind(client, models) -> None:
    choose(client, CODEX)
    await say(client, "舊的事", message_id=10)
    await say(client, "新的事", message_id=20, new_at=15)
    assert models["codex"].resumed == ["", ""] and "舊的事" not in models["codex"].shown[1]
    # Nor through <earlier/> and RECENT_MESSAGES, which read Discord.
    assert client.threads.conversation_messages(KEY) == [20]
    assert client.threads.reset_at(KEY) >= 15


async def test_new_instructions_reach_a_running_conversation(client, models) -> None:
    """A backend reads the persona when a thread starts: a new thread, the same conversation."""
    codex = models["codex"]
    choose(client, CODEX)
    await say(client, "暗號是薄荷")
    client.talks.version = "another"
    await say(client, "暗號是什麼")
    assert codex.resumed == ["", ""] and "暗號是薄荷" in codex.shown[1]
    client.memory.set_persona_off(GUILD, USER, True)
    await say(client, "再說一次")
    assert codex.resumed[-1] == "" and "暗號是薄荷" in codex.shown[2]
    await say(client, "再一次")
    assert codex.resumed[-1] == "codex-3"


async def test_a_conversation_from_before_the_record(client, models, monkeypatch) -> None:
    now = time.time()
    entry = {
        "thread_id": "codex-old",
        "at": now,
        "model": CODEX,
        "plain": False,
        "version": client.talks.version,
        "route": {"earlier": ["agy-old"]},
    }
    client.threads._by_key[KEY] = dict(entry)
    client.threads._by_message["10"] = {"thread_id": "codex-old", "key": KEY}
    said = {
        "agy-old": [Said("user", "養了貓", USER), Said("assistant", "真好")],
        "codex-old": [
            Said("user", "叫什麼好", USER),
            Said("assistant", "<search/>"),
            Said("assistant", "叫小橘"),
        ],
    }
    monkeypatch.setattr(talks, "transcript_turns", lambda config, thread: said.get(thread, []))
    models["codex"].threads["codex-old"] = "養了貓 叫小橘"
    choose(client, CODEX)
    await say(client, "再想一個")
    # The thread it had goes on, and nothing is said to it twice.
    assert models["codex"].resumed == ["codex-old"] and "養了貓" not in models["codex"].shown[0]
    monkeypatch.setattr(talks, "transcript_turns", lambda config, thread: pytest.fail("again"))
    choose(client, AGY)
    await say(client, "哪個好", replied_to=10)
    shown = models["agy"].shown[0]
    assert all(text in shown for text in ("養了貓", "叫小橘", "再想一個"))
    assert "<search/>" not in shown


async def test_two_requests_at_once_adopt_an_old_conversation_once(client, monkeypatch) -> None:
    client.threads._by_key[KEY] = {"thread_id": "codex-old", "at": time.time(), "model": CODEX}
    client.threads._by_message["10"] = {"thread_id": "codex-old", "key": KEY}

    def slowly(config, thread):
        time.sleep(0.05)
        return [Said("user", "養了貓", USER), Said("assistant", "真好")]

    monkeypatch.setattr(talks, "transcript_turns", slowly)
    first, second = await asyncio.gather(client._talk(KEY), client._talk(KEY, 10))
    assert first is second and [turn.asked for turn in first.turns] == ["養了貓"]


async def test_an_answer_that_was_not_done_yet_is_told_later(client, models) -> None:
    """A question to the other model overtakes the first one, whose answer then comes first."""
    going, asked = asyncio.Event(), asyncio.Event()
    codex, agy = models["codex"], models["agy"]

    async def slow_codex(*args, **kw):
        await going.wait()
        return await codex(*args, **kw)

    async def slower_agy(*args, **kw):
        asked.set()
        await first
        return await agy(*args, **kw)

    codex.replies = ["答一"]
    bot_module.run_codex, bot_module.run_agy = slow_codex, slower_agy  # `models` restores them
    client.queue.run = lambda operation: operation()
    choose(client, CODEX)
    first = asyncio.create_task(say(client, "第一題"))
    await asyncio.sleep(0)
    choose(client, AGY)
    second = asyncio.create_task(say(client, "第二題"))
    await asyncio.wait_for(asked.wait(), 5)
    going.set()
    await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert "still being answered" in agy.shown[0] and "答一" not in agy.shown[0]
    bot_module.run_agy = agy
    await say(client, "第三題")
    assert agy.resumed[-1] and "答一" in agy.shown[-1]


async def test_two_answers_at_once_share_one_record(client, models) -> None:
    choose(client, CODEX)
    await say(client, "一")
    await asyncio.gather(say(client, "二"), say(client, "三"))
    talk = await DiscordCodexClient(client.config)._talk(KEY)
    assert sorted(turn.asked for turn in talk.turns) == sorted("一二三")
    assert all(turn.answer == "好" for turn in talk.turns)


# ---------------------------------------------------------------------------- the record


def test_history_puts_every_answer_before_any_step() -> None:
    old = Turn("第一題", 5, answer="答一", steps=[Step("<run>a</run>", "A" * 100)])
    new = Turn("第二題", 6, "被回覆的話", ["a.png"], [Step("", "page"), Step("<run>b</run>", "B")])
    new.answer, new.sent = "答二", ["chart.png"]
    whole = history([old, new], 10_000)
    assert whole.index("[成員 5]") < whole.index("A" * 100) < whole.index("答一")
    assert whole.index("答一") < whole.index("[成員 6]") < whole.index("(Attached: a.png)")
    assert "(In reply to: 被回覆的話)" in whole and "(Files sent with it: chart.png)" in whole
    assert "<YOUR_STEP>\n<run>b</run>\n</YOUR_STEP>\nB" in whole
    # The room for one step only: the latest turn's, and it says what is missing.
    short = history([old, new], 230)
    assert "第一題" in short and "答一" in short and "A" * 100 not in short
    assert "(1 earlier steps of this answer are left out here.)" in short
    # Not even for every turn.
    assert history([old, new], 90).startswith("(1 earlier turns are left out here.)")
    assert history([], 100) == ""


def test_turns_a_thread_gets_late_are_told_as_earlier_ones() -> None:
    one, two, three = (Turn(text, 5, answer=f"答{text}") for text in ("甲", "乙", "丙"))
    two.held = ["c1"]
    talk = Talk("t", turns=[one, two, three, now := Turn("丁", 5)])
    missed = talk.unseen("c1", now)
    assert missed == [one, three] and talk.overtaken("c1", missed) == 1
    text = history(missed, 1_000, 1)
    order = ("came before", "甲", "came after", "丙")
    assert sorted(order, key=text.index) == list(order)
    # The early one has no room: nothing is out of order then.
    assert "came" not in history(missed, len("[成員 5]\n丙答丙") + 2, 1)
    assert talk.overtaken("", talk.unseen("", now)) == 0


def test_a_question_longer_than_the_budget_is_cut_in_the_middle() -> None:
    text = history([Turn("頭" + "x" * 5_000 + "尾", answer="答")], 1_000)
    assert len(text) < 1_300 and "頭" in text and "尾" in text and "答" in text


def test_a_record_stays_small(tmp_path) -> None:
    store = Talks(tmp_path)
    talk = store.new()
    for number in range(talks.MAX_TURNS + 5):
        turn = Turn(f"q{number}", answer="a")
        turn.add("s" * 9_000, "g" * 9_000)
        talk.turns.append(turn)
    for _ in range(talks.MAX_STEPS + 3):
        talk.turns[-1].add("again", "x")
    store.save(talk)
    found = Talks(tmp_path).open(talk.id)
    assert len(found.turns) == talks.MAX_TURNS and found.turns[-1].asked == "q204"
    assert found.turns[0].steps == [] and found.turns[0].left_out == 1
    assert len(found.turns[-2].steps[0].got) < talks.STEP_CHARS + 100
    assert len(found.turns[-1].steps) == talks.MAX_STEPS and found.turns[-1].left_out == 4
    assert "(4 earlier steps of this answer are left out here.)" in history(found.turns, 10**6)


def test_a_turn_still_being_answered_is_not_held() -> None:
    first, second = Turn("一", 5), Turn("二", 6)
    talk = Talk("t", turns=[first, second])
    assert talk.unseen("", second) == [first]
    assert "still being answered" in history([first], 1_000)
    talk.finish(second, "答二", CODEX, Thread("c1", False, "v"), [])
    first.answer = "答一"
    assert talk.unseen("c1", talk.turns[1]) == [first]  # told again, with its answer


def test_unknown_unreadable_and_foreign_ids_open_nothing(tmp_path) -> None:
    (tmp_path / f"{'a' * 16}.json").write_text("{not json", "utf-8")
    (tmp_path / f"{'b' * 16}.json").write_text("{}", "utf-8")
    store = Talks(tmp_path)
    for talk_id in ("a" * 16, "b" * 16, "c" * 16, "../secret", ""):
        assert store.open(talk_id) is None


def test_a_record_that_cannot_be_written_does_not_stop_the_answer(tmp_path) -> None:
    (tmp_path / "file").write_text("", "utf-8")
    store = Talks(tmp_path / "file")
    store.save(store.new())  # logged


def test_records_nothing_leads_to_are_deleted_once_a_day(tmp_path) -> None:
    import os

    names = {name: f"{name * 16}" for name in "abcd"}
    for name in names.values():
        (tmp_path / f"{name}.json").write_text(
            json.dumps({"id": name, "threads": {}, "turns": []}), "utf-8"
        )
    old = time.time() - 2 * talks.PRUNE_SECONDS
    for name in "abc":
        os.utime(tmp_path / f"{names[name]}.json", (old, old))
    store = Talks(tmp_path)
    being_used = store.open(names["b"])
    store.prune({names["a"]})
    left = {path.stem for path in tmp_path.glob("*.json")}
    assert left == {names["a"], names["b"], names["d"]} and being_used is not None
    os.utime(tmp_path / f"{names['d']}.json", (old, old))
    store.prune(set())  # not again today
    assert (tmp_path / f"{names['d']}.json").exists()

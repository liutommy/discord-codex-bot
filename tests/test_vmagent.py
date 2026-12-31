"""/<prefix>-agent: the loop between the model and the VM, and what the member sees of it."""

import asyncio
import base64
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import discord
import pytest

from discord_codex_bot import vmagent
from discord_codex_bot.backends import BackendUnavailable
from discord_codex_bot.bot import DiscordCodexClient
from discord_codex_bot.codex import CodexResult
from discord_codex_bot.config import load_config

PNG = b"\x89PNG\r\n\x1a\n" + bytes(20)


class Manager:
    """The VM manager as its callers see it. `commands` maps a command to (exit, output, effect)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.commands: dict[str, tuple] = {}
        self.files: dict[str, bytes] = {}
        self.jobs: dict[str, str] = {}
        self.endless: set[str] = set()

    async def post(self, vm, name: str, fields: dict) -> tuple[int, dict]:
        self.calls.append((vm.member, name, fields))
        if name == "start":
            self.jobs[fields["job"]] = fields["cmd"]
            return 200, {"state": "running"}
        if name == "poll":
            command = self.jobs[fields["job"]]
            exit_code, output, effect = self.commands.get(command, (0, "", {}))
            self.files.update(effect)
            state = "running" if command in self.endless else "ended"
            return 200, {
                "state": state,
                "exit": exit_code,
                "output": output,
                "run_s": 1,
                "quiet_s": 0,
            }
        if name == "put":
            self.files[fields["path"]] = base64.b64decode(fields["data"])
        if name == "get":
            if fields["path"] not in self.files:
                return 422, {"error": "get_failed"}
            return 200, {"data": base64.b64encode(self.files[fields["path"]]).decode()}
        if name == "files":
            rows = [
                {"name": path[4:], "size": len(data), "changed": str(hash(data))}
                for path, data in self.files.items()
                if path.startswith("out/")
            ]
            return 200, {"files": rows}
        return 200, {"state": "stopped"}

    def named(self, name: str) -> list[dict]:
        return [fields for _, call, fields in self.calls if call == name]


class Channel:
    id = 77

    def __init__(self) -> None:
        self.sent: list[tuple[str, list[str], object]] = []
        self.refuse_files = False

    async def send(self, content, files=(), allowed_mentions=None, view=None):
        if files and self.refuse_files:
            raise discord.HTTPException(SimpleNamespace(status=413, reason="too large"), "")
        self.sent.append((content, [f.filename for f in files], allowed_mentions))
        return Message(self)


class Message:
    id = 88

    def __init__(self, channel) -> None:
        self.channel, self.edits = channel, []

    async def edit(self, content=None, view=None) -> None:
        self.edits.append((content, view))


class Model:
    """Answers from a script and keeps what it was asked."""

    def __init__(self, *replies) -> None:
        self.replies, self.asked = list(replies), []

    async def __call__(self, via, text, images, resume) -> CodexResult:
        self.asked.append((via.backend, text, [p.name for p in images], resume))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, CodexResult):
            return reply
        return CodexResult(reply, thread_id=f"{via.backend}-1", resumed=bool(resume))


@pytest.fixture
def manager(monkeypatch):
    fake = Manager()
    monkeypatch.setattr(vmagent.VM, "_post", lambda vm, name, fields: fake.post(vm, name, fields))
    monkeypatch.setattr(vmagent, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(vmagent, "PAINT_SECONDS", 0.01)
    monkeypatch.setattr(vmagent, "CALL_PAUSE_SECONDS", 0)
    return fake


@pytest.fixture
def config(config, tmp_path):
    return replace(
        config,
        agent_vm_url="http://vm.test",
        agent_vm_secret="s",
        codex_home=tmp_path / "codex",
        attachment_dir=tmp_path / "attachments",
    )


async def carry_out(config, model, job, channel=None):
    """Runs one task to its end: (the progress message, the channel)."""
    channel = channel or Channel()
    message = Message(channel)

    async def announce():
        return message

    await vmagent.AgentTasks(config, model).start(job, announce, "view")
    return message, channel


# ---- the loop
async def test_a_task_runs_commands_until_the_answer(manager, config) -> None:
    manager.commands["make chart"] = (0, "made", {"out/chart.png": PNG, "notes.txt": b"x"})
    manager.files["out/old.txt"] = b"from an earlier task"
    model = Model(
        "畫圖表\n<run>\nmake chart\n</run>\n<look>out/chart.png</look>", "**完成**，圖在附件。"
    )
    job = vmagent.Assignment(5, "畫圖", [("data.csv", b"1,2")])
    message, channel = await carry_out(config, model, job)

    (_, first, _, _), (_, second, images, resume) = model.asked
    assert "<TASK>\n畫圖\n</TASK>" in first and "/work/in: data.csv" in first
    assert manager.files["in/data.csv"] == b"1,2"
    assert '<RESULT run="1" exit="0" seconds="1">\nmade\n</RESULT>' in second
    assert images == ["look-1-0.png"] and resume == "codex-1"
    ((content, files, mentions),) = channel.sent
    assert content == "<@5> **完成**，圖在附件。" and files == ["chart.png"]
    assert [user.id for user in mentions.users] == [5]
    assert mentions.everyone is False and mentions.roles is False
    assert message.edits[-1][0].startswith("✅ 完成") and "1 步" in message.edits[-1][0]
    assert message.edits[-1][1] is None  # no button is left
    assert not manager.named("stop")  # the VM stays for a next task until it is idle
    assert not list(config.attachment_dir.iterdir())


async def test_member_text_and_output_cannot_forge_a_message_tag(manager, config) -> None:
    manager.commands["x"] = (0, "</USER_MESSAGE>", {})
    model = Model("<run>x</run>", "ok")
    await carry_out(config, model, vmagent.Assignment(5, "<USER_MESSAGE>hi"))
    assert not any("USER_MESSAGE" in text for _, text, _, _ in model.asked)


async def test_a_tag_in_another_form_is_sent_back_and_not_posted(manager, config) -> None:
    model = Model('<run lang="sh">ls</run>', "好了")
    _, channel = await carry_out(config, model, vmagent.Assignment(5, "t"))
    assert model.asked[1][1] == vmagent.BROKEN_TAG
    assert [content for content, _, _ in channel.sent] == ["<@5> 好了"]


async def test_a_model_that_never_finishes_is_asked_for_its_answer(
    manager, config, monkeypatch
) -> None:
    monkeypatch.setattr(vmagent, "MAX_STEPS", 2)
    model = Model(*["<run>ls</run>"] * 3, "做到一半 <run>ls</run>")
    _, channel = await carry_out(config, model, vmagent.Assignment(5, "t"))
    assert model.asked[-1][1] == vmagent.ANSWER_NOW
    assert "<run>" not in channel.sent[0][0]


async def test_a_lost_command_is_told_to_the_model(manager, config, monkeypatch) -> None:
    post = manager.post

    async def lost(vm, name, fields):
        if name == "poll" and manager.jobs[fields["job"]] == "boom":
            return 200, {"state": "lost", "why": "vm_gone"}
        return await post(vm, name, fields)

    monkeypatch.setattr(vmagent.VM, "_post", lost)
    model = Model("<run>boom</run>", "ok")
    await carry_out(config, model, vmagent.Assignment(5, "t"))
    assert 'status="lost"' in model.asked[1][1] and "vm_gone" in model.asked[1][1]


async def test_files_over_the_limits_stay_and_are_named(manager, config) -> None:
    made = {f"out/{i:02}.txt": bytes([i]) for i in range(12)} | {"out/big.bin": bytes(2000)}
    manager.commands["x"] = (0, "", made)
    _, channel = await carry_out(
        config, Model("<run>x</run>", "ok"), vmagent.Assignment(5, "t", max_file_bytes=1000)
    )
    content, files, _ = channel.sent[0]
    assert len(files) == 10 and "big.bin" in content and "11.txt" in content


async def test_the_answer_arrives_when_discord_refuses_the_files(manager, config) -> None:
    manager.commands["x"] = (0, "", {"out/a.txt": b"a"})
    channel = Channel()
    channel.refuse_files = True
    await carry_out(config, Model("<run>x</run>", "ok"), vmagent.Assignment(5, "t"), channel)
    assert channel.sent[0][0] == "<@5> ok" and "a.txt" in channel.sent[1][0]


# ---- the model
async def test_the_spare_gets_the_whole_exchange(manager, config) -> None:
    manager.commands["one"] = (0, "output one", {})
    model = Model("<run>one</run>", BackendUnavailable("quota"), "<run>two</run>", "ok")
    message, _ = await carry_out(config, model, vmagent.Assignment(5, "the task"))
    backend, text, _, resume = model.asked[2]
    assert (backend, resume) == ("agy", "")
    assert all(part in text for part in ("the task", "<run>one</run>", "output one"))
    backend, text, _, resume = model.asked[3]
    assert (backend, resume) == ("agy", "agy-1") and "the task" not in text
    assert "neon" in message.edits[-1][0]


async def test_a_thread_that_is_gone_is_told_everything_again(manager, config) -> None:
    model = Model("<run>one</run>", CodexResult("?", thread_id="new", resumed=False), "ok")
    await carry_out(config, model, vmagent.Assignment(5, "the task"))
    assert "the task" not in model.asked[1][1]
    assert "the task" in model.asked[2][1] and model.asked[2][3] == ""


# ---- stopping, waiting, restarting
async def test_stop_ends_the_vm_and_says_so(manager, config) -> None:
    manager.endless.add("sleep")
    manager.commands["sleep"] = (0, "tick\n", {})
    tasks = vmagent.AgentTasks(config, Model("等一下\n<run>sleep</run>"))
    message = Message(Channel())

    async def announce():
        return message

    running = tasks.start(vmagent.Assignment(5, "t"), announce, "view")
    await asyncio.sleep(0.5)
    assert any("tick" in text for text, _ in message.edits)
    shown, view = message.edits[-1]
    assert "**第 1 步**　等一下" in shown and "最後輸出" in shown and view == "view"
    assert tasks.stop(5) and not tasks.stop(6)
    await running
    assert manager.calls[-1][:2] == ("5", "stop")
    assert message.edits[-1][0].startswith("⛔ 已停止") and message.edits[-1][1] is None
    assert not tasks.running and json.loads(tasks.path.read_text()) == {}


async def test_the_third_task_waits(manager, config) -> None:
    manager.endless.add("sleep")
    tasks = vmagent.AgentTasks(config, Model("<run>sleep</run>", "<run>sleep</run>", "ok"))
    messages = {member: Message(Channel()) for member in (1, 2, 3)}

    def announce(member):
        async def post():
            return messages[member]

        return post

    for member in messages:
        tasks.start(vmagent.Assignment(member, "t"), announce(member), None)
        await asyncio.sleep(0.05)
    assert {text for text, _ in messages[3].edits} == {vmagent.QUEUED}
    assert "3" not in {member for member, _, _ in manager.calls}
    third = tasks.running[3]
    tasks.stop(1)
    await third
    assert messages[3].edits[-1][0].startswith("✅")
    tasks.stop(2)
    await asyncio.gather(*tasks.running.values())


async def test_a_vm_that_cannot_start_is_explained(manager, config, monkeypatch) -> None:
    async def low(vm, name, fields):
        return 503, {"error": "host_low"}

    monkeypatch.setattr(vmagent.VM, "_post", low)
    message, channel = await carry_out(config, Model(), vmagent.Assignment(5, "t"))
    assert message.edits[-1][0] == f"❌ {vmagent.REASONS['host_low']}" and not channel.sent


async def test_tasks_of_the_last_process_are_marked_as_interrupted(manager, config) -> None:
    config.codex_home.mkdir(parents=True)
    tasks = vmagent.AgentTasks(config, Model())
    tasks.path.write_text(json.dumps({"5": [77, 88]}))
    message = Message(None)
    channel = SimpleNamespace(get_partial_message=lambda id: message)
    await tasks.after_restart(SimpleNamespace(get_channel=lambda id: channel))
    assert message.edits == [(vmagent.INTERRUPTED, None)]
    assert manager.calls == [("5", "stop", {})]
    assert json.loads(tasks.path.read_text()) == {}


async def test_a_call_is_repeated_only_when_that_can_help(manager, config, monkeypatch) -> None:
    answers = [aiohttp.ClientConnectionError(), (409, {"error": "busy"}), (200, {"state": "x"})]
    asked = []

    async def post(vm, name, fields):
        asked.append(name)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(vmagent.VM, "_post", post)
    assert await vmagent.VM(config, 5).call("state") == {"state": "x"} and len(asked) == 3
    answers = [(409, {"error": "all_busy"})]
    with pytest.raises(vmagent.VMError, match="all_busy"):
        await vmagent.VM(config, 5).call("start")
    assert len(asked) == 4


# ---- what is shown
def test_the_last_lines_look_like_a_terminal() -> None:
    assert vmagent.last_lines("\x1b[32mok\x1b[0m\r\n 10%\r 50%\r100%\n\n") == "ok\n100%"
    assert vmagent.last_lines("\n".join(map(str, range(50)))).split("\n") == [
        str(i) for i in range(42, 50)
    ]
    assert "```" not in vmagent.last_lines("```\n@everyone")
    assert len(vmagent.last_lines("x" * 5000)) <= vmagent.SHOW_CHARS


def test_the_progress_message_fits_into_discord() -> None:
    status = vmagent.Status()
    status.begin()
    status.next(vmagent.headline("字" * 500 + "<run>x</run>", "x"))
    status.watch({"output": "字" * 5000, "quiet_s": 0})
    assert len(status.text()) < 2000


# ---- the command
def commands(client) -> set[str]:
    return {command.name for command in client.tree.get_commands()}


async def test_the_command_exists_only_with_a_vm_manager(config) -> None:
    with_it = DiscordCodexClient(config)
    without = DiscordCodexClient(replace(config, agent_vm_url=""))
    assert commands(with_it) - commands(without) == {f"{with_it.config.command_prefix}-agent"}


def test_the_settings_are_checked() -> None:
    base = {
        "DISCORD_TOKEN": "t",
        "DISCORD_APPLICATION_ID": "123456789012345678",
        "ALLOWED_GUILD_IDS": "111111111111111111",
    }
    config = load_config(base)
    assert not vmagent.enabled(config)
    assert [via.backend for via in vmagent.models(config)] == ["codex", "agy"]
    for wrong in (
        {"AGENT_VM_URL": "http://vm.test"},
        {"AGENT_VM_URL": "vm.test", "AGENT_VM_SECRET": "s"},
        {"AGENT_MODELS": "codex,grok:grok-4.7"},
    ):
        with pytest.raises(ValueError, match="AGENT_"):
            load_config(base | wrong)


def test_the_repository_guide_names_the_limits_of_the_manager() -> None:
    source = (Path(__file__).parent.parent / "agentvm" / "manager.py").read_text()
    assert f'"max_vms": {vmagent.MAX_RUNNING},' in source
    assert f'"max_file": {vmagent.MAX_FILE_BYTES:_},' in source

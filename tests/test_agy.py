import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from discord_codex_bot import agy
from discord_codex_bot.agy import (
    PROJECTS_DIR,
    AgyUnavailable,
    ensure_project,
    project_id,
    run_agy,
)
from discord_codex_bot.backends import ThreadLost
from discord_codex_bot.config import Config


def _project_file(config: Config, pid: str, workspace: Path) -> Path:
    directory = config.agy_home / PROJECTS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{pid}.json"
    data = {"id": pid, "projectResources": {"resources": [{"folderUri": workspace.as_uri()}]}}
    path.write_text(json.dumps(data), "utf-8")
    return path


def _stream(conversation: str, response: str, status: str = "SUCCESS", error: str = "") -> str:
    result = {"conversation_id": conversation, "status": status, "response": response}
    if error:
        result["error"] = error
    return "\n".join(
        (
            json.dumps({"event": "init", "conversation_id": conversation}),
            json.dumps({"event": "result", "result": result}),
        )
    )


class FakeRun:
    """Stands in for agy._run; `replies` is consumed per call, the last one repeats."""

    def __init__(self, *replies: tuple[int, str, str]) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    async def __call__(self, args, stdin, cwd, config, on_delta=None):
        self.calls.append(dict(args=list(args), stdin=stdin, cwd=cwd))
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


@pytest.fixture
def agy_config(config: Config, tmp_path: Path) -> Config:
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws-plain").mkdir()
    return replace(
        config,
        agy_home=tmp_path,
        codex_workspace=tmp_path / "ws",
        codex_workspace_plain=tmp_path / "ws-plain",
    )


def _content(call: dict) -> str:
    assert call["stdin"].endswith("\n")
    message = json.loads(call["stdin"])
    assert message["event"] == "user"
    return message["message"]["content"]


def test_project_id_matches_the_workspace_folder_uri(agy_config: Config, tmp_path) -> None:
    workspace = agy_config.codex_workspace
    assert project_id(agy_config, workspace) == ""  # no projects dir yet
    _project_file(agy_config, "other", tmp_path / "elsewhere")
    (agy_config.agy_home / PROJECTS_DIR / "broken.json").write_text("{not json", "utf-8")
    (agy_config.agy_home / PROJECTS_DIR / "empty.json").write_text("{}", "utf-8")
    assert project_id(agy_config, workspace) == ""
    _project_file(agy_config, "mine", workspace)
    assert project_id(agy_config, workspace) == "mine"
    # an unnormalised path resolves to the same uri
    assert project_id(agy_config, workspace / "." / "ws" / "..") == "mine"


async def test_ensure_project_registers_once(agy_config: Config, monkeypatch) -> None:
    workspace = agy_config.codex_workspace

    async def register(args, stdin, cwd, config):
        _project_file(config, "fresh", cwd)
        return 0, "", ""

    monkeypatch.setattr(agy, "_run", register)
    assert await ensure_project(agy_config, workspace) == "fresh"
    calls = FakeRun((0, "", ""))
    monkeypatch.setattr(agy, "_run", calls)
    assert await ensure_project(agy_config, workspace) == "fresh"
    assert calls.calls == []  # already registered: no subprocess
    monkeypatch.setattr(agy, "_run", FakeRun((1, "", "quota exhausted")))
    with pytest.raises(RuntimeError, match="registration failed: quota exhausted"):
        await ensure_project(agy_config, agy_config.codex_workspace_plain)


async def test_ensure_project_passes_probe_arguments(agy_config: Config, monkeypatch) -> None:
    fake = FakeRun((0, "", ""))
    monkeypatch.setattr(agy, "_run", fake)
    assert await ensure_project(agy_config, agy_config.codex_workspace) == ""
    args = fake.calls[0]["args"]
    assert "--new-project" in args and args[args.index("--model") + 1] == "gemini-helium-low"
    assert fake.calls[0]["cwd"] == agy_config.codex_workspace


@pytest.fixture
def project(monkeypatch):
    seen: list[Path] = []

    async def fake_ensure(config, workspace):
        seen.append(workspace)
        return "proj-1"

    monkeypatch.setattr(agy, "ensure_project", fake_ensure)
    return seen


async def test_run_agy_builds_stream_json_arguments(
    agy_config: Config, project, monkeypatch
) -> None:
    fake = FakeRun((0, _stream("conv-1", "  答案  \n"), ""))
    monkeypatch.setattr(agy, "_run", fake)
    result = await run_agy("問題", agy_config, "gemini-helium-high", memory="- [a](a.md) — x")
    assert result.text == "答案" and result.thread_id == "conv-1" and result.resumed is False
    assert result.images == () and result.generated_dir is None
    call = fake.calls[0]
    args = call["args"]
    assert args[:4] == ["--project", "proj-1", "--model", "gemini-helium-high"]
    assert args[args.index("--output-format") + 1] == "stream-json"
    assert args[args.index("--input-format") + 1] == "stream-json"
    assert args[args.index("--print-timeout") + 1] == "600s"
    assert "--conversation" not in args and "--json-schema" not in args and "--add-dir" not in args
    assert call["cwd"] == agy_config.codex_workspace and project == [agy_config.codex_workspace]
    content = _content(call)
    assert "<USER_MESSAGE>\n問題\n</USER_MESSAGE>" in content and "<MEMORY>\n- [a]" in content


async def test_run_agy_personal_style_alone_keeps_the_persona_workspace(
    agy_config: Config, project, monkeypatch
) -> None:
    fake = FakeRun((0, _stream("c", "ok"), ""))
    monkeypatch.setattr(agy, "_run", fake)
    await run_agy("q", agy_config, "m", personal_style="條列、少於 100 字")
    assert project == [agy_config.codex_workspace]
    assert fake.calls[0]["cwd"] == agy_config.codex_workspace
    project.clear()
    await run_agy("q", agy_config, "m", personal_style="條列、少於 100 字", plain=True)
    assert project == [agy_config.codex_workspace_plain]
    assert fake.calls[-1]["cwd"] == agy_config.codex_workspace_plain


async def test_run_agy_raw_plain_and_schema(agy_config: Config, project, monkeypatch) -> None:
    fake = FakeRun((0, _stream("c", "ok"), ""))
    monkeypatch.setattr(agy, "_run", fake)
    await run_agy("verbatim", agy_config, "m", raw=True, schema=Path("/s.json"), plain=True)
    call = fake.calls[0]
    assert _content(call) == "verbatim"
    assert call["args"][call["args"].index("--json-schema") + 1] == "/s.json"
    assert call["cwd"] == agy_config.codex_workspace_plain
    assert project == [agy_config.codex_workspace_plain]


async def test_a_conversation_agy_cannot_go_on_with_is_a_lost_thread(
    agy_config: Config, project, monkeypatch
) -> None:
    """The caller asks again in a new one, with the conversation as text: only it has that."""
    fake = FakeRun((1, "", "no such conversation"))
    monkeypatch.setattr(agy, "_run", fake)
    with pytest.raises(ThreadLost, match="no such conversation"):
        await run_agy("q", agy_config, "m", resume="conv-old")
    args = fake.calls[0]["args"]
    assert args[args.index("--conversation") + 1] == "conv-old" and len(fake.calls) == 1
    # Answered, but in a new conversation: it never saw what came before.
    monkeypatch.setattr(agy, "_run", FakeRun((0, _stream("conv-new", "fresh"), "")))
    with pytest.raises(ThreadLost, match="conv-new"):
        await run_agy("q", agy_config, "m", resume="conv-old")


@pytest.mark.parametrize(
    ("err", "kind"),
    [("model is overloaded", AgyUnavailable), ("a network issue", agy.AgyNetworkError)],
)
async def test_a_failure_of_agy_itself_is_no_lost_thread(
    agy_config: Config, project, monkeypatch, err, kind
) -> None:
    monkeypatch.setattr(agy, "_run", FakeRun((1, "", err)))
    with pytest.raises(kind):
        await run_agy("q", agy_config, "m", resume="conv-old")


async def test_run_agy_resumed_success_is_marked(agy_config: Config, project, monkeypatch) -> None:
    monkeypatch.setattr(agy, "_run", FakeRun((0, _stream("conv-old", "more"), "")))
    result = await run_agy("q", agy_config, "m", resume="conv-old")
    assert result.resumed is True and result.thread_id == "conv-old"


async def test_run_agy_images_add_dirs_and_prompt_suffix(
    agy_config: Config, project, tmp_path, monkeypatch
) -> None:
    (tmp_path / "req-b").mkdir()
    (tmp_path / "req-a").mkdir()
    images = [
        tmp_path / "req-b" / "1.png",
        tmp_path / "req-a" / "2.png",
        tmp_path / "req-b" / "3.jpg",
    ]
    fake = FakeRun((0, _stream("c", "看到了"), ""))
    monkeypatch.setattr(agy, "_run", fake)
    await run_agy("這是什麼", agy_config, "m", images=images, raw=True)
    args = fake.calls[0]["args"]
    dirs = [args[i + 1] for i, a in enumerate(args) if a == "--add-dir"]
    assert dirs == [str(tmp_path / "req-a"), str(tmp_path / "req-b")]  # sorted, deduplicated
    content = _content(fake.calls[0])
    listed = "、".join(str(p) for p in images)
    assert content.startswith("這是什麼\n\n（附件圖片：" + listed + "。")
    assert content.endswith("不要搜尋或執行指令。）")


async def test_run_agy_raises_on_error_status_or_empty_response(
    agy_config: Config, project, monkeypatch
) -> None:
    monkeypatch.setattr(agy, "_run", FakeRun((0, _stream("c", "", "ERROR", "boom"), "")))
    with pytest.raises(RuntimeError, match="code 0: ERROR: boom"):
        await run_agy("q", agy_config, "m")
    monkeypatch.setattr(agy, "_run", FakeRun((3, "", "x\ny\nz\nlast")))
    with pytest.raises(RuntimeError, match=r"code 3: y \| z \| last"):
        await run_agy("q", agy_config, "m")
    monkeypatch.setattr(agy, "_run", FakeRun((0, _stream("c", "  \n"), "  model idle  ")))
    with pytest.raises(RuntimeError, match=r"no response \(model idle\)"):
        await run_agy("q", agy_config, "m")
    monkeypatch.setattr(agy, "_run", FakeRun((0, "not json at all", "")))
    with pytest.raises(RuntimeError, match="no response$"):
        await run_agy("q", agy_config, "m")


def test_environment_is_minimal_and_pins_home(agy_config: Config, monkeypatch) -> None:
    monkeypatch.setenv("DISCORD_TOKEN", "secret")
    env = agy._environment(agy_config)
    assert "DISCORD_TOKEN" not in env and env["HOME"] == str(agy_config.agy_home)
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"


async def test_run_streams_agent_text_deltas_while_agy_runs(monkeypatch, config) -> None:
    """A stand-in `agy` prints step_update lines with pauses; on_delta must see the text grow
    before the process ends, and the full stdout must still parse."""
    from discord_codex_bot import agy as agy_module

    def update(delta, state):
        return json.dumps(
            {
                "event": "step_update",
                "step_update": {"step_type": "agent_response", "state": state, "text_delta": delta},
            }
        )

    events = [
        json.dumps({"event": "init", "conversation_id": "c1"}),
        update("Hel", "ACTIVE"),
        "SLEEP",
        update("lo", "DONE"),
        json.dumps(
            {
                "event": "result",
                "result": {"conversation_id": "c1", "response": "Hello", "status": "SUCCESS"},
            }
        ),
    ]
    script = ";".join(
        "sleep 0.05" if e == "SLEEP" else "printf '%s\\n' '" + e.replace("'", "'\\''") + "'"
        for e in events
    )
    real_exec = asyncio.create_subprocess_exec

    async def fake_exec(program, *args, **kwargs):
        return await real_exec("sh", "-c", script, **kwargs)

    monkeypatch.setattr(agy_module.asyncio, "create_subprocess_exec", fake_exec)
    seen = []

    async def on_delta(text):
        seen.append(text)

    code, out, err = await agy_module._run(["x"], "{}", Path("/tmp"), config, on_delta)
    assert code == 0 and seen == ["Hel", "Hello"]
    assert agy_module.parse_stream(out) == ("c1", "Hello", "")


@pytest.mark.parametrize(
    ("reply", "unavailable"),
    [
        ((1, "", "Error: RESOURCE_EXHAUSTED: quota exceeded for model"), True),
        ((1, "", "HTTP 503 Service Unavailable"), True),
        ((1, "", "model is overloaded, try again later"), True),
        # agy 1.3.x, a spent quota (Neon's weekly pool): a fallback, not a broken install
        ((1, "", "Your AI credits balance is too low to continue."), True),
        ((0, _stream("c", ""), ""), True),  # no reply at all
        ((2, "", "settings.json: unexpected token"), False),  # broken install: surfaces
        ((1, "", "unknown flag --print-timeout"), False),
    ],
)
async def test_run_agy_marks_only_availability_failures_for_fallback(
    agy_config: Config, project, monkeypatch, reply, unavailable
) -> None:
    # A routed turn falls back on AgyUnavailable; bad settings must reach the failure alert
    # instead of being answered quietly by a spare (Codex on PR #33).
    monkeypatch.setattr(agy, "_run", FakeRun(reply))
    with pytest.raises(RuntimeError) as raised:
        await run_agy("q", agy_config, "gemini-helium-high")
    assert isinstance(raised.value, agy.AgyUnavailable) is unavailable


async def test_a_dropped_connection_is_its_own_kind_of_unavailable(
    agy_config: Config, project, monkeypatch
) -> None:
    # What agy printed on 2026-10-17 for runs cut off partway: still a fallback, and told apart
    # so a background batch can try it once more.
    reply = (3, "", "ERROR: There was a network issue connecting to the server, please try again.")
    monkeypatch.setattr(agy, "_run", FakeRun(reply))
    with pytest.raises(agy.AgyNetworkError):
        await run_agy("q", agy_config, "gemini-helium-high")
    monkeypatch.setattr(agy, "_run", FakeRun((1, "", "HTTP 503 Service Unavailable")))
    with pytest.raises(agy.AgyUnavailable) as other:
        await run_agy("q", agy_config, "gemini-helium-high")
    assert not isinstance(other.value, agy.AgyNetworkError)


async def test_a_streamed_line_longer_than_64_kib_is_read(
    tmp_path: Path, config: Config, monkeypatch
) -> None:
    """asyncio's line reader stops at 64 KiB by default; one long agy event (a long answer in
    one text_delta) raised ValueError, which neither fell back nor reaped agy."""
    import sys

    real = asyncio.create_subprocess_exec
    text = "長" * 40_000  # 120 KB of UTF-8 in one line
    event = json.dumps(
        {
            "event": "step_update",
            "step_update": {"step_type": "agent_response", "text_delta": text},
        },
        ensure_ascii=False,
    )
    script = f"import sys; sys.stdout.write({event!r} + '\\n')"

    async def fake_exec(program, *args, **kw):
        return await real(sys.executable, "-c", script, **{**kw, "env": None})

    monkeypatch.setattr(agy.asyncio, "create_subprocess_exec", fake_exec)
    seen = []

    async def on_delta(accumulated):
        seen.append(len(accumulated))

    code, out, _err = await agy._run([], "", tmp_path, config, on_delta=on_delta)
    assert code == 0 and seen == [len(text)] and text in out


def test_a_schema_run_returns_only_the_structured_output() -> None:
    from discord_codex_bot import agy as agy_module
    from discord_codex_bot.tracking import ContentItem, parse_classifier_result

    # The shape agy 1.x prints for --json-schema (seen on every tracking classification that
    # fell back to agy): `response` repeats the finish call with its display fields.
    decision = {
        "category": "livestream",
        "confidence": 0.95,
        "external_item_id": "2111057712532647953",
        "matched_topics": [],
        "message": "",
        "notify": False,
        "reason": "直播宣傳，不是新卡情報。",
    }
    result = {
        "conversation_id": "c9",
        "status": "SUCCESS",
        "response": json.dumps(
            {"decisions": [decision], "toolAction": "Returning", "toolSummary": "Return decisions"}
        )
        + "\n",
        "structured_output": {"decisions": [decision]},
    }
    out = json.dumps({"event": "result", "result": result}, ensure_ascii=False)
    conversation, response, error = agy_module.parse_stream(out)
    assert (conversation, error) == ("c9", "") and json.loads(response) == {"decisions": [decision]}
    item = ContentItem(
        1, 1, "2111057712532647953", "https://x.com/a/status/1", "t", "", "2026-10-17", "post"
    )
    assert parse_classifier_result(response, [item])[0].notify is False

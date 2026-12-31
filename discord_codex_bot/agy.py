from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Sequence
from pathlib import Path

from . import computer, imagegen, quota
from .backends import BackendUnavailable
from .codex import (
    MAX_PROCESS_OUTPUT_BYTES,
    CodexResult,
    _kill_process_group,
    _prompt,
    output_style,
)
from .config import Config

LOGGER = logging.getLogger(__name__)
PROJECTS_DIR = Path(".gemini/config/projects")
CREDITS_SPENT = "credits balance is too low"  # agy 1.3.x: the model's pool is spent
# What agy says when the model or service cannot answer right now (quota, rate limit, capacity,
# a 5xx, a deadline), as opposed to a broken install or settings, which must surface.
_UNAVAILABLE = re.compile(
    r"quota|rate.?limit|resource.?exhausted|\b429\b|\b50[234]\b|overload|capacity|"
    r"unavailable|temporar|deadline|try again|credits balance is too low",
    re.IGNORECASE,
)


class AgyUnavailable(BackendUnavailable):
    """agy could not answer for a reason outside the Bot — a timeout, an empty reply, a model or
    service out of quota or capacity. A routed turn falls back on it; anything else agy reports
    (bad settings, registration, the output limit) stays a plain error and is alerted."""


# agy lost its connection to the model service partway through a run. Seen at any point of a
# run (before the first step, after 41 s, after 87 s) while runs of 280 s went through, so it is
# a passing failure, not a limit on how long a run may take.
NETWORK = re.compile(r"network issue", re.IGNORECASE)


class AgyNetworkError(AgyUnavailable):
    """The connection dropped mid-run: the same request may well go through a moment later."""


def _environment(config: Config) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(config.agy_home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",  # the image pins what it installed
        "TERM": "dumb",
    }


def project_id(config: Config, workspace: Path) -> str:
    """The agy project whose only resource is `workspace`, or "" when none exists yet.

    `--new-project` writes one <id>.json per project under ~/.gemini/config/projects with a
    `projectResources.resources[].folderUri`; AGENTS.md is only honoured inside a project.
    """
    wanted = workspace.resolve().as_uri()
    directory = config.agy_home / PROJECTS_DIR
    if not directory.is_dir():
        return ""
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        resources = (data.get("projectResources") or {}).get("resources") or []
        if any(r.get("folderUri") == wanted for r in resources):
            return str(data.get("id", ""))
    return ""


class _OutputTooLong(Exception):
    """A streamed line longer than the process output cap."""


async def _read_stream(process, on_delta) -> tuple[bytes, bytes]:
    """Read stdout line by line, reporting the accumulated agent text as each `step_update`
    text_delta lands; stderr is drained alongside so neither pipe can fill up and stall agy."""
    out: list[bytes] = []
    accumulated = ""

    async def stdout_lines() -> None:
        nonlocal accumulated
        while True:
            try:
                line = await process.stdout.readline()
            except ValueError as error:  # one line over the reader's limit
                raise _OutputTooLong from error
            if not line:
                return
            out.append(line)
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            update = event.get("step_update") if event.get("event") == "step_update" else None
            if update and update.get("step_type") == "agent_response" and update.get("text_delta"):
                accumulated += str(update["text_delta"])
                await on_delta(accumulated)

    stderr_task = asyncio.ensure_future(process.stderr.read())
    await stdout_lines()
    await process.wait()
    return b"".join(out), await stderr_task


async def _run(
    args: list[str], stdin: str, cwd: Path, config: Config, on_delta=None
) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        "agy",
        *args,
        cwd=str(cwd),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_environment(config),
        start_new_session=True,
        # One streamed event can carry a long answer in one line; the default 64 KiB line limit
        # raised ValueError. The whole output is bounded by the same cap below.
        limit=MAX_PROCESS_OUTPUT_BYTES,
    )
    try:
        if on_delta is None:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(stdin.encode("utf-8")), timeout=config.codex_timeout_seconds
            )
        else:
            process.stdin.write(stdin.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()
            stdout, stderr = await asyncio.wait_for(
                _read_stream(process, on_delta), timeout=config.codex_timeout_seconds
            )
    except TimeoutError:
        await _kill_process_group(process)
        raise AgyUnavailable("agy request timed out") from None
    except _OutputTooLong:  # one line over the cap: the output is over it too
        await _kill_process_group(process)
        raise RuntimeError("agy output exceeded the process limit") from None
    except asyncio.CancelledError:
        await _kill_process_group(process)  # a cancelled request must not leave agy running
        raise
    if len(stdout) + len(stderr) > MAX_PROCESS_OUTPUT_BYTES:
        raise RuntimeError("agy output exceeded the process limit")
    return (
        process.returncode or 0,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


def check_pool(model: str, pools: quota.AgyQuota | None = None) -> None:
    """Every agy call goes through here first: a pool under its reserve, or spent, is
    AgyUnavailable without calling agy, so the usual fallback answers instead."""
    pools = pools or quota.shared
    group = quota.group_of(model)
    if pools is not None and not pools.usable(group):
        raise AgyUnavailable(f"agy pool {group} is under its reserve or spent")


def note_spent(model: str, error: Exception, pools: quota.AgyQuota | None = None) -> None:
    """agy said the model's pool is spent: skip the pool until it resets."""
    pools = pools or quota.shared
    if pools is not None and CREDITS_SPENT in str(error).lower():
        pools.mark_spent(quota.group_of(model))


async def read_usage(config: Config) -> dict | None:
    """agy's own quota reading (`/usage`: groups of buckets with remaining_fraction and
    reset_time), or None when it cannot be read. It starts no conversation and spends nothing.
    --print-timeout: logged out, agy would otherwise wait for a sign-in."""
    args = ["-p", "/usage", "--output-format", "json", "--print-timeout", "30s"]
    try:
        code, out, _err = await _run(args, "", config.codex_workspace, config)
    except (OSError, RuntimeError, AgyUnavailable) as error:
        LOGGER.warning("agy usage unreadable: %s", type(error).__name__)
        return None
    try:
        reading = json.loads(out[out.index("{") :])
    except ValueError:
        reading = None
    if code != 0 or not isinstance(reading, dict) or reading.get("status") != "SUCCESS":
        detail = reading.get("error") if isinstance(reading, dict) else "no JSON"
        LOGGER.warning("agy usage unreadable: %s", str(detail)[:120])
        return None
    return reading


async def ensure_project(config: Config, workspace: Path) -> str:
    """Register `workspace` as an agy project once; AGENTS.md is only honoured inside a project."""
    existing = project_id(config, workspace)
    if existing:
        return existing
    code, _out, err = await _run(
        [
            "--new-project",
            "-p",
            "回覆 OK",
            "--model",
            config.agy_probe_model,
            "--output-format",
            "json",
        ],
        "",
        workspace,
        config,
    )
    if code != 0:
        raise RuntimeError(f"agy project registration failed: {err.strip()[-200:]}")
    return project_id(config, workspace)


def parse_stream(stdout: str) -> tuple[str, str, str]:
    """(conversation_id, response text, error) from an agy stream-json run."""
    conversation = ""
    response = ""
    error = ""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("event") == "result":
            result = event.get("result") or {}
            conversation = str(result.get("conversation_id") or conversation)
            response = str(result.get("response") or "")
            # With --json-schema, `response` is the finish call's arguments as written, which
            # also carry its display fields (toolAction, toolSummary) and fail a strict schema
            # check; `structured_output` is the object the schema asked for, and nothing else.
            if isinstance(result.get("structured_output"), (dict, list)):
                response = json.dumps(result["structured_output"], ensure_ascii=False)
            if result.get("status") not in (None, "SUCCESS"):
                error = f"{result.get('status')}: {result.get('error') or ''}"
        elif event.get("event") == "init":
            conversation = str(event.get("conversation_id") or conversation)
    return conversation, response, error


async def run_agy(
    user_prompt: str,
    config: Config,
    model: str,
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
) -> CodexResult:
    """One turn on Antigravity CLI with the same contract as run_codex. `on_delta(text)` is
    called with the accumulated answer as agy streams it.

    Images are made visible by adding their directory to the workspace (--add-dir) and telling the
    model to open them with view_file; agy has no attach-image flag in print mode.
    """
    # Same rule as run_codex: a member with a personal style gets the persona-free workspace.
    workspace = config.codex_workspace_plain if plain else config.codex_workspace
    project = await ensure_project(config, workspace)
    prompt = (
        user_prompt
        if raw
        else _prompt(
            user_prompt,
            memory,
            output_style(config),
            personal_style,
            links,
            help,
            files,
            speaker,
            history=history,
            image_gen=imagegen.prompt_note(config),
            computer=computer.prompt_note(config),
            entry=entry,
            recent=recent,
        )
    )
    args = ["--project", project, "--model", model, "--output-format", "stream-json"]
    args += ["--input-format", "stream-json", "--print-timeout", f"{config.codex_timeout_seconds}s"]
    if resume:
        args += ["--conversation", resume]
    if schema is not None:
        args += ["--json-schema", str(schema)]
    if images:
        for directory in sorted({image.parent for image in images}):
            args += ["--add-dir", str(directory)]
        listed = "、".join(str(image) for image in images)
        prompt += (
            f"\n\n（附件圖片：{listed}。回答前先用 view_file 逐一打開這些檔案，"
            "不要搜尋或執行指令。）"
        )
    stdin = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
    code, out, err = await _run(args, stdin, workspace, config, on_delta)
    if code != 0 and resume:
        LOGGER.warning("agy resume of %s failed (%s); starting a new conversation", resume, code)
        index = args.index("--conversation")
        args = args[:index] + args[index + 2 :]
        resume = ""
        code, out, err = await _run(args, stdin, workspace, config, on_delta)
    conversation, response, error = parse_stream(out)
    if code != 0 or error:
        summary = error or " | ".join(err.strip().splitlines()[-3:])
        if NETWORK.search(summary):
            kind: type[Exception] = AgyNetworkError
        else:
            kind = AgyUnavailable if _UNAVAILABLE.search(summary) else RuntimeError
        raise kind(f"agy exited with code {code}: {summary}")
    if not response.strip():
        detail = f" ({err.strip()[-160:]})" if err.strip() else ""
        raise AgyUnavailable("agy returned no response" + detail)
    return CodexResult(response.strip(), (), None, conversation, bool(resume))

#!/usr/bin/python3
"""Opens a pull request when an agent CLI has a newer release. It never merges one.

    dcb-cli-update.py          # what launchd runs every hour: does the work once per ISO week
    dcb-cli-update.py --now    # do it now, whatever the state file says

The new versions are written on top of origin/main in a worktree of its own, the images that change
are built in the OrbStack machine under test tags, and each new CLI is checked there with the live
login. The pull request lists the results, as a draft unless every check passed. A pull request
that was closed is a refusal: the same versions are not offered again. A failed run is mailed and
tried again the next day.

Settings come from the environment (see com.example.dcb-cli-update.plist). Runs on the system
/usr/bin/python3, standard library only.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

REPO = Path(os.environ.get("DCB_CLI_REPO", "~/discord-codex-bot")).expanduser()
STATE = Path(os.environ.get("DCB_CLI_STATEDIR", "~/.local/state/dcb-cli-update")).expanduser()
MACHINE = os.environ.get("DCB_CLI_MACHINE", "dcb")
NOTIFY = shlex.split(os.environ.get("DCB_CLI_NOTIFY", ""))

REMOTE = "/var/tmp/dcb-cli-update"  # the tree inside the machine
TAG = "dcb-cli-update"
TITLES = {"codex": "Codex", "grok": "Grok", "agy": "Antigravity"}
# name -> (compose service, build context, /tmp options, memory, commands to run in the new image)
BOT = ("bot", ".", "noexec,size=256m", "1g")
CHECKS = {
    "codex": (*BOT, ["/app/.venv/bin/python /app/scripts/cli_check.py codex"]),
    "agy": (*BOT, ["/app/.venv/bin/python /app/scripts/cli_check.py agy"]),
    "grok": (
        "xsearch",
        "xsearch",
        "size=128m",
        "768m",
        [
            "sh /srv/smoke-layer2.sh",
            "python3 /srv/smoke-mentions.py",
            "python3 /srv/smoke-images.py",
        ],
    ),
}
# The only output that may reach a public pull request: a check's own verdict, and only its start.
VERDICT = re.compile(r"^(?:OK|FAIL|BLOCKED|INCONCLUSIVE|SKIP)\b.*", re.MULTILINE)
QUOTA = re.compile(r"QuotaExhausted|usage limit", re.IGNORECASE)
LOGIN_MARGIN = 3600  # seconds the Grok login must still last: a check must not have to renew it

RUN_CHECK = r"""
id=$(docker ps -q --filter "label=com.docker.compose.service=$1")
[ "$(printf '%s\n' "$id" | grep -c .)" = 1 ] || { echo "no single running $1 container"; exit 125; }
docker rm -f dcb-cli-check >/dev/null 2>&1 || true
timeout -k 10 900 docker run --rm --name dcb-cli-check --volumes-from "$id" \
    --network "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$id")" \
    --read-only --tmpfs "/tmp:rw,nosuid,$3,uid=1000,gid=1000" --memory "$4" \
    --init --pids-limit 384 --cap-drop ALL --security-opt no-new-privileges:true \
    --entrypoint sh "$2" -c "$5" 2>&1
"""
LOGIN_LEFT = r"""
id=$(docker ps -q --filter label=com.docker.compose.service=xsearch)
docker exec "$id" python3 -c \
    'import sys; sys.path.insert(0, "/srv"); import server; print(int(server.login_expires_in()))'
"""
CLEAN_UP = r"""
docker rm -f dcb-cli-check >/dev/null 2>&1
docker image ls --format '{{.Repository}}:{{.Tag}}' "$1" | xargs -r docker image rm >/dev/null 2>&1
rm -rf "$2"
"""


class Later(Exception):
    """Not now, and nothing is wrong: the next hourly run tries again."""


def log(text: str) -> None:
    print(f"{datetime.datetime.now():%F %T} {text}", flush=True)


def run(*command: str, cwd: Path | None = None, timeout: int = 120, **kwargs) -> str:
    """The command's standard output; anything but exit code 0 is an error naming its last lines."""
    done = subprocess.run(
        command, cwd=cwd, timeout=timeout, text=True, capture_output=True, **kwargs
    )
    if done.returncode:
        tail = " | ".join((done.stderr or done.stdout).strip().splitlines()[-3:])
        raise RuntimeError(f"{' '.join(command[:4])[:80]}: exit code {done.returncode}: {tail}")
    return done.stdout


def in_machine(script: str, *args: str) -> list[str]:
    return ["orb", "-m", MACHINE, "-u", "root", "bash", "-c", "cd /\n" + script, "dcb", *args]


def notify(subject: str, body: str) -> None:
    if not NOTIFY:
        return
    try:
        run(*NOTIFY, subject, input=body + "\n")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        log(f"the notice was not sent: {error}")


def wait_for_login() -> None:
    left = int(run(*in_machine(LOGIN_LEFT)))
    if left <= 0:
        raise RuntimeError("the Grok login has expired, or cannot be read")
    if left < LOGIN_MARGIN:
        raise Later("the Grok login is about to be renewed")


def check(name: str) -> list[tuple[str, bool, str]]:
    """(command, passed, what may be published) for each check of one CLI."""
    if name == "grok":
        wait_for_login()  # again: the builds and the other checks may have taken an hour
    service, _, tmpfs, memory, commands = CHECKS[name]
    results = []
    for command in commands:
        args = (service, f"{TAG}:{service}", tmpfs, memory, command)
        done = subprocess.run(
            in_machine(RUN_CHECK, *args), timeout=1000, text=True, capture_output=True
        )
        output = done.stdout + done.stderr
        log(f"{command}: exit code {done.returncode}\n{output.strip()[-2000:]}")
        if done.returncode == 125:  # docker's own, or no live container: nothing was checked
            raise RuntimeError(f"{command} did not start: {output.strip()[-200:]}")
        passed = done.returncode == 0
        # A check that failed late has printed OK for its earlier parts.
        verdicts = [line for line in VERDICT.findall(output) if line.startswith("OK") == passed]
        said = verdicts[-1][:160] if verdicts else f"exit code {done.returncode}"
        if not passed and QUOTA.search(output):
            said = "BLOCKED: the account's usage limit"
        results.append((command, passed, said))
    return results


def build(tree: Path, names: list[str]) -> None:
    archive = subprocess.run(
        ["git", "archive", "HEAD"], cwd=tree, timeout=120, check=True, capture_output=True
    ).stdout
    unpack = 'rm -rf "$1" && mkdir -p "$1" && tar -xf - -C "$1"'
    subprocess.run(
        in_machine(unpack, REMOTE), input=archive, timeout=300, check=True, capture_output=True
    )
    for service, context in sorted({CHECKS[name][:2] for name in names}):
        log(f"building the {service} image")
        script = 'timeout -k 10 3000 docker build -q -t "$1" "$2"'
        run(*in_machine(script, f"{TAG}:{service}", f"{REMOTE}/{context}"), timeout=3100)


def description(changes: list[tuple[str, str, str]], results: dict) -> str:
    versions = "\n".join(f"- {TITLES[name]}：{old} → {new}" for name, old, new in changes)
    checks = "\n".join(
        f"- {'通過' if passed else '**未通過**'}：`{command}`（{TITLES[name]}）：`{said}`"
        for name, rows in results.items()
        for command, passed, said in rows
    )
    files = "`python3 scripts/cli_versions.py --write`"
    return f"""## Summary

{versions}

版本與雜湊由 {files} 寫入。此 PR 由每週的版本檢查建立，不會自動合併。

## Test Plan

以此 commit 建置測試映像（執行環境的架構），在與線上相同限制的容器內執行：

{checks}

其他架構的映像：未建置。標為未通過的檢查須重跑通過後才能合併。

## Risk

新版 CLI 的參數、輸出格式或工具限制可能改變。失效時該後端的回答會失敗或改由備援模型回答。
新版啟動後可能轉換其家目錄的資料庫，舊版不一定能讀取。

## How to revert

revert 合併 commit 後重新部署，映像即回到先前的版本。已轉換的資料庫不會隨之還原。
"""


def pull_request(tree: Path, branch: str, title: str, body: str, draft: bool) -> str:
    # --force: a run that was killed here left the branch without a pull request.
    run("git", "push", "--force", "origin", f"HEAD:refs/heads/{branch}", cwd=tree)
    command = ["gh", "pr", "create", "--base", "main", "--head", branch, "--title", title]
    try:
        out = run(*command, "--body-file", "-", *["--draft"][: int(draft)], cwd=tree, input=body)
    except Exception:
        # Without its pull request the branch would only make the next push fail.
        run("git", "push", "origin", "--delete", branch, cwd=tree)
        raise
    return out.strip().splitlines()[-1]


def update(tree: Path) -> str:
    """Do the work in a fresh worktree; what happened, for the log."""
    run("git", "worktree", "add", "--detach", str(tree), "origin/main", cwd=REPO)
    script = [sys.executable, "scripts/cli_versions.py", "--write"]
    lines = run(*script, cwd=tree, timeout=900).splitlines()
    changes = sorted(tuple(line.split()) for line in lines)
    if not changes:
        return "every CLI is at its newest release"
    names = [name for name, _, _ in changes]
    branch = "build/cli-" + "-".join(f"{name}-{new}" for name, _, new in changes)
    query = ["gh", "pr", "list", "--state", "all", "--head", branch, "--json", "url"]
    if found := json.loads(run(*query, cwd=tree)):
        return f"already offered: {found[0]['url']}"
    if "grok" in names:
        wait_for_login()

    title = "build(cli): 升級 " + "、".join(f"{TITLES[name]} {new}" for name, _, new in changes)
    was = "\n".join(f"{TITLES[name]} 原為 {old}，改為 {new}。" for name, old, new in changes)
    run("git", "commit", "-a", "-m", title, "-m", was, cwd=tree)
    build(tree, names)
    results = {name: check(name) for name in names}
    draft = not all(passed for rows in results.values() for _, passed, _ in rows)
    url = pull_request(tree, branch, title, description(changes, results), draft)
    state = "草稿，有檢查未通過" if draft else "檢查全部通過"
    notify(f"CLI 升版 PR（{state}）", f"{url}\n\n{description(changes, results)}")
    return f"opened {url}{' as a draft' if draft else ''}"


def clean_up(tree: Path) -> None:
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(tree)], cwd=REPO, capture_output=True
    )
    subprocess.run(["git", "worktree", "prune"], cwd=REPO, capture_output=True)
    subprocess.run(in_machine(CLEAN_UP, TAG, REMOTE), timeout=300, capture_output=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--now", action="store_true", help="do it now, whatever the state says")
    args = parser.parse_args(argv)
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(STATE / "lock", "w")  # held until the process ends
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another run is in progress")
        return 0
    file, today = STATE / "state.json", datetime.date.today()
    week = "{}-W{:02}".format(*today.isocalendar()[:2])
    try:
        state = json.loads(file.read_text())
    except (OSError, ValueError):
        state = {}
    if not args.now and (state.get("week") == week or state.get("failed") == str(today)):
        return 0
    tree = STATE / "tree"
    try:
        clean_up(tree)  # what an interrupted run left
        run("git", "fetch", "origin", "main", cwd=REPO)
        log(update(tree))
        state = {"week": week}
    except Later as reason:
        log(f"later: {reason}")
        return 0
    except Exception as error:
        log(f"failed: {error}")
        notify("CLI 版本檢查失敗", f"{error}\n\n明天會再試一次。")
        state = {**state, "failed": str(today)}
        return 1
    finally:
        # Before cleaning up, which can fail too.
        scratch = file.with_suffix(".new")
        scratch.write_text(json.dumps(state) + "\n")
        os.replace(scratch, file)
        clean_up(tree)
    return 0


if __name__ == "__main__":
    sys.exit(main())

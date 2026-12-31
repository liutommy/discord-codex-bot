"""deploy/orbstack/mac/dcb-cli-update.py: offers newer CLIs in a pull request once a week, as a
draft unless every check passed, never twice, and leaves nothing behind. Real git, stubbed rest."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "orbstack" / "mac" / "dcb-cli-update.py"
TODAY = datetime.date.today()
BRANCH = "build/cli-grok-1.1"

STUBS = {
    # orb -m dcb -u root bash -c <script> dcb <the script's own arguments>
    "orb": (
        'script="$7"; shift 8\n'
        'case "$script" in\n'
        '  *login_expires_in*) echo asked >> "$BOX/login"\n'
        '    [ "$(wc -l < "$BOX/login")" -gt 1 ] && LOGIN_LEFT="${LOGIN_LATER:-$LOGIN_LEFT}"\n'
        '    echo "${LOGIN_LEFT:-20000}" ;;\n'
        '  *"tar -xf"*) cat > "$BOX/tree.tar" ;;\n'
        '  *"docker build"*) echo "build $1" >> "$BOX/calls"; exit "${BUILD_EXIT:-0}" ;;\n'
        '  *"docker run"*) echo "check $5" >> "$BOX/calls"\n'
        '    case "$5" in *"${FAILING:-nothing}"*) printf "%b" "$SAYS"\n'
        '      exit "${CHECK_EXIT:-1}" ;; esac\n'
        '    echo "OK: fine" ;;\n'
        '  *"docker image rm"*) echo "clean up" >> "$BOX/calls" ;;\n'
        '  *) echo "unexpected: $script" >&2; exit 9 ;;\n'
        "esac\n"
    ),
    "gh": (
        'echo "gh $*" >> "$BOX/calls"\n'
        'case "$*" in\n'
        '  "pr list"*) echo "${FOUND:-[]}" ;;\n'
        '  "pr create"*) cat > "$BOX/body"; echo https://example.com/pull/7\n'
        '    exit "${CREATE_EXIT:-0}" ;;\n'
        "  *) exit 9 ;;\n"
        "esac\n"
    ),
    "notify": 'echo "notify $1" >> "$BOX/calls"; cat > "$BOX/mail"\n',
}
# What the test repository has in place of the real version check.
VERSIONS = """
import pathlib
pin = pathlib.Path("xsearch/Dockerfile")
if pin.read_text() == "1.0\\n":
    pin.write_text("1.1\\n")
    print("grok 1.0 1.1")
"""


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class Mac:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.state = tmp, tmp / "state"
        self.origin, self.repo = tmp / "origin.git", tmp / "repo"
        (tmp / "bin").mkdir()
        for name, body in STUBS.items():
            stub = tmp / "bin" / name
            stub.write_text("#!/bin/sh\n" + body)
            stub.chmod(0o755)
        self.env = {
            "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}",
            "HOME": str(tmp),
            "BOX": str(tmp),
            "DCB_CLI_REPO": str(self.repo),
            "DCB_CLI_STATEDIR": str(self.state),
            "DCB_CLI_NOTIFY": "notify",
        }
        for who in ("AUTHOR", "COMMITTER"):
            self.env |= {f"GIT_{who}_NAME": "a", f"GIT_{who}_EMAIL": "a@example.com"}
        git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=tmp)
        git("clone", "-q", str(self.origin), str(self.repo), cwd=tmp)
        files = {"scripts/cli_versions.py": VERSIONS, "xsearch/Dockerfile": "1.0\n"}
        for file, text in files.items():
            (self.repo / file).parent.mkdir()
            (self.repo / file).write_text(text)
        git("checkout", "-q", "-B", "main", cwd=self.repo)
        git("add", "scripts", "xsearch", cwd=self.repo)
        self.push("first")

    def push(self, message: str) -> None:
        who = ("-c", "user.name=a", "-c", "user.email=a@example.com")
        git(*who, "commit", "-q", "-a", "-m", message, cwd=self.repo)
        git("push", "-q", "origin", "main", cwd=self.repo)

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        (self.tmp / "calls").write_text("")
        (self.tmp / "login").write_text("")
        done = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )
        # Whatever happened, no worktree is left.
        assert not (self.state / "tree").exists()
        assert len(git("worktree", "list", cwd=self.repo).splitlines()) == 1
        return done

    @property
    def calls(self) -> str:
        return (self.tmp / "calls").read_text()

    def branches(self) -> list[str]:
        return git("branch", "--format=%(refname:short)", cwd=self.origin).split()

    def remember(self, **state: str) -> None:
        self.state.mkdir(exist_ok=True)
        (self.state / "state.json").write_text(json.dumps(state))


@pytest.fixture
def mac(tmp_path):
    return Mac(tmp_path)


def test_a_newer_release_becomes_a_pull_request(mac):
    done = mac.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert mac.branches() == [BRANCH, "main"]
    assert git("show", f"{BRANCH}:xsearch/Dockerfile", cwd=mac.origin) == "1.1"
    assert git("show", "main:xsearch/Dockerfile", cwd=mac.origin) == "1.0"
    create = next(line for line in mac.calls.splitlines() if line.startswith("gh pr create"))
    assert "--draft" not in create and "Grok 1.1" in create
    assert mac.calls.count("check ") == 3 and "build dcb-cli-update:xsearch" in mac.calls
    assert mac.calls.splitlines()[-1] == "clean up"
    assert "Grok：1.0 → 1.1" in (mac.tmp / "body").read_text()
    assert "https://example.com/pull/7" in (mac.tmp / "mail").read_text()
    assert "merge" not in mac.calls


def test_the_images_are_built_from_the_new_versions(mac):
    mac.run()
    pin = subprocess.run(
        ["tar", "-xOf", str(mac.tmp / "tree.tar"), "xsearch/Dockerfile"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert pin.stdout == "1.1\n"


def test_a_failed_check_makes_a_draft_and_publishes_only_the_verdict(mac):
    said = "OK: first part\\naccount someone@example.com\\nFAIL: a shell command ran\\n"
    mac.run(FAILING="smoke-images", SAYS="log: FAIL someone@example.com\\n" + said)
    assert "--draft" in mac.calls
    body = (mac.tmp / "body").read_text()
    assert "**未通過**：`python3 /srv/smoke-images.py`（Grok）：`FAIL: a shell command ran`" in body
    assert "someone@example.com" not in body and "first part" not in body


def test_a_spent_account_is_named_as_the_reason(mac):
    mac.run(FAILING="smoke-mentions", SAYS="Traceback\\nserver.QuotaExhausted: team 123\\n")
    body = (mac.tmp / "body").read_text()
    assert "--draft" in mac.calls
    assert "BLOCKED: the account's usage limit" in body and "team 123" not in body


def test_a_version_already_offered_is_left_alone(mac):
    done = mac.run(FOUND='[{"url": "https://example.com/pull/3"}]')
    assert done.returncode == 0 and "pull/3" in done.stdout
    assert mac.branches() == ["main"]
    assert "check " not in mac.calls and "notify" not in mac.calls


def test_the_work_is_done_once_a_week(mac):
    mac.run()
    mac.run()
    assert mac.calls == ""
    mac.remember(week="2020-W01")
    mac.run(FOUND='[{"url": "x"}]')
    assert "gh pr list" in mac.calls


def test_nothing_newer_is_a_quiet_week(mac):
    (mac.repo / "xsearch/Dockerfile").write_text("1.1\n")
    mac.push("newest")
    assert mac.run().returncode == 0
    assert "gh" not in mac.calls and "notify" not in mac.calls
    mac.run()
    assert mac.calls == ""


def test_a_failure_is_mailed_once_and_tried_again_the_next_day(mac):
    assert mac.run(BUILD_EXIT="1").returncode == 1
    assert "notify CLI 版本檢查失敗" in mac.calls and mac.branches() == ["main"]
    mac.run()
    assert mac.calls == ""
    mac.remember(failed=str(TODAY - datetime.timedelta(days=1)))
    mac.run()
    assert "gh pr create" in mac.calls


def test_a_refused_pull_request_takes_its_branch_back(mac):
    assert mac.run(CREATE_EXIT="1").returncode == 1
    assert mac.branches() == ["main"]
    assert mac.run("--now").returncode == 0
    assert mac.branches() == [BRANCH, "main"]


def test_a_login_about_to_be_renewed_waits_for_the_next_hour(mac):
    assert mac.run(LOGIN_LEFT="600").returncode == 0
    assert "check " not in mac.calls and "notify" not in mac.calls
    mac.run()
    assert "gh pr create" in mac.calls


def test_the_login_is_checked_again_after_the_build(mac):
    assert mac.run(LOGIN_LATER="600").returncode == 0
    assert "build " in mac.calls and "check " not in mac.calls and "gh pr create" not in mac.calls


def test_an_expired_login_is_mailed(mac):
    assert mac.run(LOGIN_LEFT="-5").returncode == 1
    assert "notify CLI 版本檢查失敗" in mac.calls


def test_a_check_that_never_ran_opens_nothing(mac):
    done = mac.run(FAILING="smoke-layer2", CHECK_EXIT="125", SAYS="no single running container")
    assert done.returncode == 1 and mac.branches() == ["main"]
    assert "notify CLI 版本檢查失敗" in mac.calls


def test_a_machine_that_cannot_be_reached_is_mailed_once(mac):
    (mac.tmp / "bin" / "orb").unlink()
    path = f"{mac.tmp / 'bin'}:/usr/bin:/bin"
    assert mac.run(PATH=path).returncode == 1
    assert "notify" in mac.calls
    mac.run(PATH=path)
    assert mac.calls == ""


def test_a_branch_left_without_a_pull_request_is_replaced(mac):
    (mac.repo / "xsearch/Dockerfile").write_text("1.0\n\n")
    git("checkout", "-q", "-b", "stray", cwd=mac.repo)
    who = ("-c", "user.name=a", "-c", "user.email=a@example.com")
    git(*who, "commit", "-q", "-a", "-m", "interrupted", cwd=mac.repo)
    git("push", "-q", "origin", f"stray:refs/heads/{BRANCH}", cwd=mac.repo)
    assert mac.run().returncode == 0
    assert git("show", f"{BRANCH}:xsearch/Dockerfile", cwd=mac.origin) == "1.1"


def test_a_leftover_worktree_does_not_stop_the_next_run(mac):
    mac.state.mkdir()
    git("worktree", "add", "-q", "--detach", str(mac.state / "tree"), "origin/main", cwd=mac.repo)
    assert mac.run().returncode == 0
    assert "gh pr create" in mac.calls

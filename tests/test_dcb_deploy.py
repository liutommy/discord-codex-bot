"""deploy/orbstack dcb-deploy and dcb-auto-deploy: a commit goes live only when it is the tip of
main with a passed CI, and a failed deploy puts the last good commit and its images back."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SBIN = ROOT / "deploy" / "orbstack" / "machine" / "usr" / "local" / "sbin"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the scripts need jq")

COMPOSE = {
    "services": {
        "bot": {"build": {"context": "."}, "image": "bot:local"},
        "searxng": {"image": "searxng/searxng:latest"},
    }
}
# An image is a file named like its tag that holds the commit it was built from; $W/running holds
# the commit the bot container runs.
STUBS = {
    "runuser": 'while [ "$1" != -- ]; do shift; done; shift; exec "$@"\n',
    "flock": '[ -n "$LOCK_BUSY" ] && exit 1; exit 0\n',
    "timeout": 'shift; exec "$@"\n',
    "docker": (
        'echo "docker $*" >> "$W/calls"\n'
        'case "$*" in\n'
        '  *" config --format json") cat "$W/compose.json" ;;\n'
        '  *" build")\n'
        '    [ -n "$BUILD_FAIL" ] && { echo "pip: no such package"; exit 1; }\n'
        '    git -C "$W/repo" rev-parse HEAD > "$W/images/bot:local" ;;\n'
        '  "tag "*)\n'
        '    [ "$3" = "$TAG_FAIL" ] && exit 1; cp "$W/images/$2" "$W/images/$3" ;;\n'
        '  "ps -a "*) echo "bot $(cat "$W/running")"; echo "searxng s1" ;;\n'
        '  *" ps -aq bot") echo cid ;;\n'
        '  "inspect -f "*)\n'
        '    if grep -qx "$(cat "$W/running")" "$W/bad"; then echo "$BAD_STATE"\n'
        '    else echo "true healthy"; fi ;;\n'
        '  "exec "*) echo "Bot：${CONN:-已連線} · 延遲 1 ms" ;;\n'
        "esac\n"
    ),
    "curl": (
        'echo "curl $*" >> "$W/calls"\n[ -f "$W/checks.json" ] || exit 22\ncat "$W/checks.json"\n'
    ),
}
DCB_UP = (
    'echo "dcb-up $*" >> "$W/calls"; [ -n "$UP_FAIL" ] && exit 1\n'
    '[ -e "$W/repo/.hold" ] || cp "$W/images/bot:local" "$W/running"\n'
)


def _git(cwd: Path, *args: str) -> str:
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    return subprocess.run(
        ["git", *ident, *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class Machine:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.state, self.repo = tmp, tmp / "state", tmp / "repo"
        self.dev = tmp / "dev"
        self.dev.mkdir()
        _git(self.dev, "init", "-q", "-b", "main")
        self.old = self.commit("old")
        _git(tmp, "clone", "-q", str(self.dev), str(self.repo))
        for directory in ("bin", "sbin", "images", "state"):
            (tmp / directory).mkdir()
        for name, body in STUBS.items():
            self._script(tmp / "bin" / name, "#!/bin/sh\n" + body)
        self._script(tmp / "sbin" / "dcb-up", "#!/bin/sh\n" + DCB_UP)
        shutil.copy(SBIN / "dcb-deploy", tmp / "sbin" / "dcb-deploy")
        (tmp / "compose.json").write_text(json.dumps(COMPOSE))
        (tmp / "images" / "bot:local").write_text(self.old + "\n")
        (tmp / "running").write_text(self.old + "\n")
        (tmp / "bad").touch()
        (tmp / "calls").touch()
        (tmp / "dcb").write_text(
            f"DCB_REPO={self.repo}\nDCB_PROJECT=proj\nDCB_USER=t\nDCB_LOGDIR={tmp / 'logs'}\n"
            f"DCB_STATEDIR={self.state}\nDCB_SBIN={tmp / 'sbin'}\nDCB_LOCK_FILE={tmp / 'lock'}\n"
            "DCB_DEPLOY_POLL=0\n"
        )

    @staticmethod
    def _script(path: Path, text: str) -> None:
        path.write_text(text)
        path.chmod(0o755)

    def commit(self, text: str) -> str:
        (self.dev / "code").write_text(text)
        _git(self.dev, "add", "code")
        _git(self.dev, "commit", "-qm", text)
        return _git(self.dev, "rev-parse", "HEAD")

    def break_commit(self, sha: str) -> None:
        with (self.tmp / "bad").open("a") as bad:
            bad.write(sha + "\n")

    def _run(self, script: Path, *args: str, **env: str) -> int:
        result = subprocess.run(
            ["bash", str(script), *args],
            env={
                **os.environ,
                "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}",
                "W": str(self.tmp),
                "DCB_CONFIG": str(self.tmp / "dcb"),
                "BAD_STATE": "true unhealthy",
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.out = result.stdout + result.stderr
        return result.returncode

    def deploy(self, sha: str, **env: str) -> int:
        return self._run(SBIN / "dcb-deploy", sha, **env)

    def auto(self, *runs: dict, **env: str) -> int:
        """One timer run; `runs` are the check runs GitHub reports (none given: the API fails)."""
        checks = self.tmp / "checks.json"
        checks.unlink(missing_ok=True)
        if runs:
            checks.write_text(json.dumps({"check_runs": [r for r in runs if r]}))
        origin = _git(self.repo, "remote", "get-url", "origin")
        # The checkout says github.com; git itself is sent to the local repository.
        _git(self.repo, "remote", "set-url", "origin", "https://github.com/some/repo.git")
        env |= {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.dev}.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/some/repo.git",
        }
        try:
            return self._run(SBIN / "dcb-auto-deploy", **env)
        finally:
            _git(self.repo, "remote", "set-url", "origin", origin)

    def read(self, name: str) -> str:
        path = self.tmp / name
        return path.read_text().strip() if path.exists() else ""

    @property
    def calls(self) -> list[str]:
        return self.read("calls").splitlines()

    @property
    def head(self) -> str:
        return _git(self.repo, "rev-parse", "HEAD")

    def assert_live(self, sha: str) -> None:
        assert (self.read("running"), self.head) == (sha, sha), self.out
        assert self.read("images/bot:local") == self.read("images/bot:last-good") == sha
        assert self.read("state/deployed") == sha


@pytest.fixture
def machine(tmp_path) -> Machine:
    return Machine(tmp_path)


def _check(conclusion: str | None = "success", app: str = "github-actions") -> dict:
    status = "completed" if conclusion else "in_progress"
    return {"status": status, "conclusion": conclusion, "app": {"slug": app}}


def test_a_good_commit_goes_live_and_becomes_the_last_good_one(machine) -> None:
    new = machine.commit("new")
    assert machine.deploy(new) == 0, machine.out
    machine.assert_live(new)
    assert "recreated: bot ;" in machine.out and "已連線" in machine.out
    assert not (machine.state / "deploy-failed").exists()
    assert not (machine.state / "deploy-attempts").exists()
    assert not [c for c in machine.calls if c.startswith("docker tag searxng")]


@pytest.mark.parametrize("state", ["true unhealthy", "true starting", "false unhealthy"])
def test_a_commit_that_does_not_get_healthy_is_rolled_back(machine, state) -> None:
    good = machine.commit("good")
    assert machine.deploy(good) == 0, machine.out
    bad = machine.commit("bad")
    machine.break_commit(bad)
    assert machine.deploy(bad, BAD_STATE=state) == 1
    machine.assert_live(good)
    record = machine.read("state/deploy-failed")
    assert record.startswith(bad + " ") and f"rolled back to {good[:12]}; reason:" in record


def test_the_first_deploy_rolls_back_to_what_was_running(machine) -> None:
    bad = machine.commit("bad")
    machine.break_commit(bad)
    assert machine.deploy(bad) == 1
    machine.assert_live(machine.old)


def test_a_bot_that_never_connects_is_a_failure(machine) -> None:
    new = machine.commit("new")
    assert machine.deploy(new, CONN="未連線") == 1
    assert "does not report connected" in machine.read("state/deploy-failed")
    assert machine.read("state/deployed") == machine.old


def test_a_failed_build_keeps_the_running_version(machine) -> None:
    new = machine.commit("new")
    assert machine.deploy(new, BUILD_FAIL="1") == 1
    machine.assert_live(machine.old)
    assert "pip: no such package" in machine.read("state/deploy-failed")


def test_a_rollback_that_does_not_come_up_says_so(machine) -> None:
    new = machine.commit("new")
    assert machine.deploy(new, UP_FAIL="1") == 1
    record = machine.read("state/deploy-failed")
    assert f"rolled back to {machine.old[:12]}, but it is not up: dcb-up rc=1" in record
    assert machine.head == machine.old


def test_a_rollback_without_its_images_says_so(machine) -> None:
    new = machine.commit("new")
    assert machine.deploy(new, BUILD_FAIL="1", TAG_FAIL="bot:local") == 1
    assert "ROLLBACK FAILED (image tags" in machine.read("state/deploy-failed")


def test_a_deploy_that_cannot_be_recorded_is_reported(machine) -> None:
    good = machine.commit("good")
    assert machine.deploy(good) == 0
    new = machine.commit("new")
    assert machine.deploy(new, TAG_FAIL="bot:last-good") == 1
    assert "could not be recorded" in machine.read("state/deploy-failed")
    assert machine.read("state/deployed") == good


def test_a_later_good_commit_clears_the_failure(machine) -> None:
    bad = machine.commit("bad")
    machine.break_commit(bad)
    assert machine.deploy(bad) == 1
    fix = machine.commit("fix")
    assert machine.deploy(fix) == 0, machine.out
    machine.assert_live(fix)
    assert not (machine.state / "deploy-failed").exists()


def test_a_commit_that_is_not_the_tip_changes_nothing(machine) -> None:
    first = machine.commit("first")
    machine.commit("second")
    assert machine.deploy(first) == 3
    assert machine.head == machine.old
    assert not [c for c in machine.calls if c.endswith(" build")]
    assert not (machine.state / "deploy-failed").exists()


def test_a_busy_lock_changes_nothing(machine) -> None:
    assert machine.deploy(machine.commit("new"), LOCK_BUSY="1") == 3
    assert machine.head == machine.old and machine.calls == []


def test_tracked_local_changes_are_refused_and_kept(machine) -> None:
    new = machine.commit("new")
    (machine.repo / "code").write_text("edited by hand")
    assert machine.deploy(new) == 1
    assert (machine.repo / "code").read_text() == "edited by hand"
    assert machine.head == machine.old
    assert "tracked local changes" in machine.read("state/deploy-failed")


def test_hold_builds_but_does_not_mark_the_commit_good(machine) -> None:
    new = machine.commit("new")
    (machine.repo / ".hold").touch()
    assert machine.deploy(new) == 0, machine.out
    assert machine.read("running") == machine.read("state/deployed") == machine.old
    assert machine.read("images/bot:last-good") == machine.old


def test_auto_deploys_the_tip_once_ci_has_passed(machine) -> None:
    machine.commit("first")
    tip = machine.commit("second")
    assert machine.auto(_check()) == 0, machine.out
    machine.assert_live(tip)
    (curl,) = [c for c in machine.calls if c.startswith("curl ")]
    assert f"/repos/some/repo/commits/{tip}/check-runs" in curl and "check_name=test" in curl
    # Deployed: the next run asks nobody.
    assert machine.auto(_check()) == 0
    assert len([c for c in machine.calls if c.startswith("curl ")]) == 1


@pytest.mark.parametrize(
    ("runs", "verdict"),
    [
        ([], "unreadable"),
        ([{}], "missing"),
        ([_check(None)], "running"),
        ([_check("failure")], "failed"),
        ([_check("cancelled")], "failed"),
        ([_check(), _check("failure")], "failed"),
        ([_check(app="some-other-app")], "missing"),
    ],
    ids=["api-error", "none", "running", "failure", "cancelled", "one-of-two", "other-app"],
)
def test_auto_does_not_deploy_without_a_passed_ci(machine, runs, verdict) -> None:
    machine.commit("new")
    assert machine.auto(*runs) == 0
    assert f"CI {verdict}; not deploying" in machine.out
    assert machine.head == machine.old
    assert not [c for c in machine.calls if c.startswith("docker")]
    machine.auto(*runs)  # the same state is logged once
    assert machine.read("logs/dcb-auto-deploy.log").count("not deploying") == 1


def test_auto_tries_a_failed_commit_once_and_the_next_one_again(machine) -> None:
    bad = machine.commit("bad")
    machine.break_commit(bad)
    assert machine.auto(_check()) == 1
    builds = [c for c in machine.calls if c.endswith(" build")]
    assert machine.auto(_check()) == 0
    assert [c for c in machine.calls if c.endswith(" build")] == builds
    machine.assert_live(machine.old)
    fix = machine.commit("fix")
    assert machine.auto(_check()) == 0, machine.out
    machine.assert_live(fix)


def test_auto_gives_up_on_a_commit_whose_deploy_was_cut_off_twice(machine) -> None:
    tip = machine.commit("new")
    attempts = machine.state / "deploy-attempts"
    attempts.write_text(f"{tip} 2\n")
    assert machine.auto(_check(), LOCK_BUSY="1") == 0  # still running: not cut off
    assert not (machine.state / "deploy-failed").exists()
    assert machine.auto(_check()) == 0
    assert machine.read("state/deploy-failed").startswith(f"{tip} ")
    assert machine.head == machine.old


def test_auto_repeats_a_deploy_that_was_cut_off_once(machine) -> None:
    tip = machine.commit("new")
    (machine.state / "deploy-attempts").write_text(f"{tip} 1\n")
    _git(machine.repo, "pull", "-q")  # the cut-off run had already moved the checkout
    (machine.state / "deployed").write_text(machine.old + "\n")
    shutil.copy(machine.tmp / "images" / "bot:local", machine.tmp / "images" / "bot:last-good")
    assert machine.auto(_check()) == 0, machine.out
    machine.assert_live(tip)


def test_auto_does_nothing_while_held(machine) -> None:
    machine.commit("new")
    (machine.repo / ".hold").touch()
    assert machine.auto(_check()) == 0
    assert machine.calls == [] and machine.head == machine.old

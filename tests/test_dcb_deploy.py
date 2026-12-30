"""deploy/orbstack dcb-deploy and dcb-auto-deploy: a commit goes live only when it is the tip of
main with a passed CI, and a failed deploy puts the last good commit and its images back."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SBIN = ROOT / "deploy" / "orbstack" / "machine" / "usr" / "local" / "sbin"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the scripts need jq")

COMPOSE = {
    "services": {
        "bot": {"build": {"context": "."}, "image": "bot:local"},
        "sandbox": {"build": {"context": "./sandbox"}, "image": "sandbox:local"},
        "searxng": {"image": "searxng/searxng:latest"},
    },
    "networks": {"default": {}},
}
# An image is a file named like its tag that holds the commit it was built from; $W/running holds
# the commit the bot container runs. compose.json is a file of the commit; containers/ and networks/
# hold one file per container (by service) and network of the project.
STUBS = {
    "runuser": 'while [ "$1" != -- ]; do shift; done; shift; exec "$@"\n',
    "flock": '[ -n "$LOCK_BUSY" ] && exit 1; exit 0\n',
    "timeout": 'shift; case "$*" in $HANGS) exit 124 ;; esac; exec "$@"\n',
    "docker": (
        'echo "docker $*" >> "$W/calls"\n'
        'case "$*" in\n'
        '  *"--profile * config --format json") cat "$W/repo/compose.json" ;;\n'
        '  *" config --format json")\n'
        '    jq "[.services[] | select(.profiles) | .networks[]?] as \\$only\n'
        "      | del(.services[] | select(.profiles)) | .networks |= with_entries(\n"
        '        select([.key] | inside(\\$only) | not))" "$W/repo/compose.json" ;;\n'
        '  *" build")\n'
        '    [ -n "$BUILD_FAIL" ] && { echo "pip: no such package"; exit 1; }\n'
        '    git -C "$W/repo" rev-parse HEAD > "$W/images/bot:local"\n'
        '    [ -n "$BUILD_KILLED" ] && kill -9 0\n'
        '    cp "$W/images/bot:local" "$W/images/sandbox:local" ;;\n'
        '  "tag "*)\n'
        '    case "$3" in $TAG_FAIL) exit 1 ;; esac; cp "$W/images/$2" "$W/images/$3" ;;\n'
        '  "images "*) ls "$W/images" ;;\n'
        '  "rmi "*) rm "$W/images/$2" ;;\n'
        '  "buildx prune "*) cp "$W/state/deployed" "$W/pruned_at"\n'
        '    if { true >&9; } 2>/dev/null; then touch "$W/prune_has_the_lock"; fi\n'
        '    if [ -n "$PRUNE_FAIL" ]; then echo "prune: no daemon"; echo help; exit 1; fi ;;\n'
        '  "ps -aq --filter network=net-new") echo c-bot ;;\n'
        '  "ps -a "*) for c in $(ls "$W/containers"); do\n'
        '    if [ $c = bot ]; then echo "bot $(cat "$W/running")"\n'
        '    else echo "$c c-$c"; fi; done ;;\n'
        '  "rm -f "*) [ "$3" = "$RM_FAIL" ] && exit 1; rm "$W/containers/${3#c-}" ;;\n'
        '  "network ls "*) for n in $(ls "$W/networks"); do echo "$n net-$n"; done ;;\n'
        '  "network rm "*) [ "$3" = net-new ] && [ -e "$W/containers/bot" ] && exit 1\n'
        '    rm "$W/networks/${3#net-}" ;;\n'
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
    '[ -e "$W/repo/.hold" ] && exit 0\n'
    'cp "$W/images/bot:local" "$W/running"\n'
    "for k in services networks; do\n"
    '  for n in $(jq -r ".$k | map_values(select(.profiles == null)) | keys[]"'
    ' "$W/repo/compose.json"); do\n'
    '  [ $k = services ] && touch "$W/containers/$n" || touch "$W/networks/$n"; done; done\n'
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
        for directory in ("bin", "sbin", "images", "state", "containers", "networks"):
            (tmp / directory).mkdir()
        for name, body in STUBS.items():
            self._script(tmp / "bin" / name, "#!/bin/sh\n" + body)
        self._script(tmp / "sbin" / "dcb-up", "#!/bin/sh\n" + DCB_UP)
        shutil.copy(SBIN / "dcb-deploy", tmp / "sbin" / "dcb-deploy")
        for service in COMPOSE["services"]:
            (tmp / "containers" / service).touch()
        (tmp / "networks" / "default").touch()
        for image in ("bot:local", "sandbox:local"):
            (tmp / "images" / image).write_text(self.old + "\n")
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

    def commit(self, text: str, compose: dict = COMPOSE) -> str:
        (self.dev / "code").write_text(text)
        (self.dev / "compose.json").write_text(json.dumps(compose))
        _git(self.dev, "add", "code", "compose.json")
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
            start_new_session=True,  # BUILD_KILLED kills the whole process group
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
        for image in ("bot", "sandbox"):
            assert self.read(f"images/{image}:local") == sha
            assert self.read(f"images/{image}:dcb-good-{sha[:12]}") == sha
        assert self.read("state/deployed") == sha
        assert not (self.state / "deploying").exists()

    @property
    def failures(self) -> list[str]:
        """What dcb-wake.sh mails: "<commit> <what happened>" per failed deploy."""
        return [line.split(" ", 2)[2] for line in self.read("state/deploy-failures").splitlines()]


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
    assert not [c for c in machine.calls if c.startswith("docker tag searxng")]
    # Only the newest good version keeps its tags.
    assert not (machine.tmp / "images" / f"bot:dcb-good-{machine.old[:12]}").exists()


@pytest.mark.parametrize("setting, size", [("", "10GB"), ("DCB_BUILD_CACHE_MAX=7GB\n", "7GB")])
def test_a_good_deploy_trims_the_build_cache_to_a_size(machine, setting, size) -> None:
    with (machine.tmp / "dcb").open("a") as config:
        config.write(setting)
    new = machine.commit("new")
    assert machine.deploy(new) == 0, machine.out
    prunes = [c for c in machine.calls if c.startswith("docker buildx prune")]
    assert prunes == [f"docker buildx prune --builder default -f --max-used-space {size}"]
    assert machine.read("pruned_at") == new  # the deploy was recorded before
    assert not (machine.tmp / "prune_has_the_lock").exists()
    assert "WARN" not in machine.out


@pytest.mark.parametrize(
    "env, why",
    [
        ({"PRUNE_FAIL": "1"}, "(rc 1): prune: no daemon"),
        ({"HANGS": "docker buildx prune *"}, "(rc 124): "),
    ],
)
def test_a_build_cache_that_cannot_be_trimmed_does_not_fail_the_deploy(machine, env, why) -> None:
    new = machine.commit("new")
    assert machine.deploy(new, **env) == 0, machine.out
    machine.assert_live(new)
    assert f"WARN cannot trim the build cache to 10GB {why}" in machine.out
    assert machine.failures == [] and not (machine.state / "deploy-failed").exists()


def test_a_failed_deploy_leaves_the_build_cache_alone(machine) -> None:
    assert machine.deploy(machine.commit("new"), BUILD_FAIL="1") == 1
    assert not [c for c in machine.calls if c.startswith("docker buildx prune")]


@pytest.mark.parametrize("state", ["true unhealthy", "true starting", "false unhealthy"])
def test_a_commit_that_does_not_get_healthy_is_rolled_back(machine, state) -> None:
    good = machine.commit("good")
    assert machine.deploy(good) == 0, machine.out
    bad = machine.commit("bad")
    machine.break_commit(bad)
    assert machine.deploy(bad, BAD_STATE=state) == 1
    machine.assert_live(good)
    assert machine.read("state/deploy-failed") == bad
    (failure,) = machine.failures
    assert failure.startswith(f"{bad} rolled back to {good[:12]}; reason: the bot")


def test_the_first_deploy_rolls_back_to_what_was_running(machine) -> None:
    bad = machine.commit("bad")
    machine.break_commit(bad)
    assert machine.deploy(bad) == 1
    machine.assert_live(machine.old)


def test_a_bot_that_never_connects_is_a_failure(machine) -> None:
    new = machine.commit("new")
    assert machine.deploy(new, CONN="未連線") == 1
    assert "does not report connected" in machine.failures[0]
    assert machine.read("state/deployed") == machine.old


def test_a_failed_build_keeps_the_running_version(machine) -> None:
    new = machine.commit("new")
    assert machine.deploy(new, BUILD_FAIL="1") == 1
    machine.assert_live(machine.old)
    assert "pip: no such package" in machine.failures[0]


def test_a_rollback_that_does_not_come_up_says_so(machine) -> None:
    new = machine.commit("new")
    assert machine.deploy(new, UP_FAIL="1") == 1
    assert (
        f"rolled back to {machine.old[:12]}, but it is not up: dcb-up rc=1" in machine.failures[0]
    )
    assert machine.head == machine.old
    # The files are back, so the next dcb-up may start them.
    assert not (machine.state / "deploying").exists()


def test_a_rollback_without_its_images_leaves_the_deploy_unfinished(machine) -> None:
    new = machine.commit("new")
    assert machine.deploy(new, BUILD_FAIL="1", TAG_FAIL="*:local") == 1
    assert f"ROLLBACK to {machine.old[:12]} FAILED" in machine.failures[0]
    assert machine.read("state/deploying") == new  # dcb-up starts nothing and recovers later
    assert not [c for c in machine.calls if c.startswith("dcb-up")]


@pytest.mark.parametrize("image", ["bot", "sandbox"])
def test_a_version_whose_images_cannot_all_be_kept_is_rolled_back_whole(machine, image) -> None:
    good = machine.commit("good")
    assert machine.deploy(good) == 0
    new = machine.commit("new")
    assert machine.deploy(new, TAG_FAIL=f"{image}:dcb-good-{new[:12]}") == 1
    assert "could not be recorded" in machine.failures[0]
    machine.assert_live(good)


def test_a_rollback_removes_what_only_the_failed_version_had(machine) -> None:
    good = machine.commit("good")
    assert machine.deploy(good) == 0
    more = {
        "services": {**COMPOSE["services"], "worker": {"image": "worker:1"}},
        "networks": {**COMPOSE["networks"], "new": {}},
    }
    bad = machine.commit("bad", more)
    machine.break_commit(bad)
    assert machine.deploy(bad) == 1
    machine.assert_live(good)
    assert {p.name for p in (machine.tmp / "containers").iterdir()} == set(COMPOSE["services"])
    assert {p.name for p in (machine.tmp / "networks").iterdir()} == {"default"}


def test_a_rollback_stops_a_service_that_only_the_failed_version_started(machine) -> None:
    def compose(**refresh) -> dict:
        one_shot = {"image": "bot:local", "networks": ["refresh_net"], **refresh}
        return {
            "services": {**COMPOSE["services"], "data-refresh": one_shot},
            "networks": {**COMPOSE["networks"], "refresh_net": {}},
        }

    good = machine.commit("good", compose(profiles=["refresh"]))
    assert machine.deploy(good) == 0
    bad = machine.commit("bad", compose())
    machine.break_commit(bad)
    assert machine.deploy(bad) == 1
    machine.assert_live(good)
    assert {p.name for p in (machine.tmp / "containers").iterdir()} == set(COMPOSE["services"])
    # compose config leaves out a network that only a service of a profile uses; it is no leftover.
    assert "docker network rm net-refresh_net" not in machine.calls


def test_a_rollback_that_cannot_remove_leftovers_is_tried_again(machine) -> None:
    services = {**COMPOSE["services"], "worker": {"image": "worker:1"}}
    bad = machine.commit("bad", COMPOSE | {"services": services})
    machine.break_commit(bad)
    assert machine.deploy(bad, RM_FAIL="c-worker") == 1
    assert "but it is not up: cannot remove" in machine.failures[0]
    assert machine.read("state/deploying") == bad
    assert machine.deploy("--recover") == 1
    machine.assert_live(machine.old)
    assert not (machine.tmp / "containers" / "worker").exists()


def test_a_later_good_commit_keeps_the_failure_for_the_mail(machine) -> None:
    bad = machine.commit("bad")
    machine.break_commit(bad)
    assert machine.deploy(bad) == 1
    fix = machine.commit("fix")
    assert machine.deploy(fix) == 0, machine.out
    machine.assert_live(fix)
    assert not (machine.state / "deploy-failed").exists()
    assert machine.failures[0].startswith(bad)


def _cut_off(machine: Machine, sha: str) -> None:
    """Killed in the build: the checkout has moved and only the first image is the new one."""
    assert machine.deploy(sha, BUILD_KILLED="1") == -signal.SIGKILL
    assert (machine.head, machine.read("images/bot:local")) == (sha, sha)
    assert machine.read("images/sandbox:local") != sha


def test_recover_rolls_a_cut_off_deploy_back(machine) -> None:
    good = machine.commit("good")
    assert machine.deploy(good) == 0
    new = machine.commit("new")
    _cut_off(machine, new)
    assert machine.deploy("--recover") == 1
    machine.assert_live(good)
    assert machine.failures == [
        f"{new} rolled back to {good[:12]}; reason: "
        "the deploy was cut off before it finished (reboot or kill)"
    ]
    assert machine.auto(_check()) == 0  # not tried again
    machine.assert_live(good)


def test_recover_restores_the_images_of_a_good_commit_cut_off_while_built_again(machine) -> None:
    good = machine.commit("good")
    assert machine.deploy(good) == 0
    assert machine.deploy(good, BUILD_KILLED="1") == -signal.SIGKILL
    (machine.tmp / "images" / "bot:local").write_text("half built\n")
    assert machine.deploy("--recover") == 1
    machine.assert_live(good)
    assert machine.failures[0].startswith(f"{good} rolled back to {good[:12]}; ")


def test_a_deploy_by_hand_after_a_cut_off_one_starts_from_the_good_version(machine) -> None:
    new = machine.commit("new")
    _cut_off(machine, new)
    assert machine.deploy(new, BUILD_FAIL="1") == 1
    machine.assert_live(machine.old)
    assert machine.deploy(new) == 0, machine.out
    machine.assert_live(new)


def test_the_same_failure_twice_in_a_row_is_one_line(machine) -> None:
    new = machine.commit("new")
    for _ in range(2):
        assert machine.deploy(new, BUILD_FAIL="1") == 1
    assert len(machine.failures) == 1


def test_a_checkout_ahead_of_main_is_never_built(machine) -> None:
    ahead = machine.commit("pushed, then taken back")
    _git(machine.repo, "pull", "-q")
    _git(machine.dev, "reset", "-q", "--hard", machine.old)
    assert machine.deploy(machine.old) == 1
    assert "commits that are not on main" in machine.failures[0]
    assert machine.head == ahead
    assert not [c for c in machine.calls if c.endswith(" build")]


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
    assert "tracked local changes" in machine.failures[0]


def test_hold_builds_but_does_not_mark_the_commit_good(machine) -> None:
    new = machine.commit("new")
    (machine.repo / ".hold").touch()
    assert machine.deploy(new) == 0, machine.out
    assert machine.read("running") == machine.read("state/deployed") == machine.old
    assert machine.read(f"images/bot:dcb-good-{machine.old[:12]}") == machine.old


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


def test_auto_leaves_an_unfinished_deploy_alone(machine) -> None:
    machine.commit("new")
    (machine.state / "deploying").write_text("x\n")
    assert machine.auto(_check()) == 0
    assert machine.calls == [] and machine.head == machine.old


def test_auto_does_nothing_while_held(machine) -> None:
    machine.commit("new")
    (machine.repo / ".hold").touch()
    assert machine.auto(_check()) == 0
    assert machine.calls == [] and machine.head == machine.old

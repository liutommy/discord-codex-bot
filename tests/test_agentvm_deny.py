"""deploy/orbstack/mac/agentvm-deny.sh with a stand-in for orb."""

import os
import pathlib
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).parent.parent / "deploy/orbstack/mac/agentvm-deny.sh"


@pytest.fixture
def run(tmp_path):
    def call(answer):
        orb = tmp_path / "orb"
        orb.write_text(f"#!/bin/sh\n{answer}\n")
        orb.chmod(0o755)
        env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "HOME": str(tmp_path)}
        done = subprocess.run(["sh", SCRIPT, "dcb", tmp_path / "deny.txt"], env=env, check=False)
        return done.returncode

    return call


def test_the_file_follows_the_address(run, tmp_path):
    deny = tmp_path / "deny.txt"
    assert run("echo ok 203.0.113.5") == 0
    assert deny.read_text() == "203.0.113.5\n"
    os.utime(deny, (0, 0))
    assert run("echo stale 203.0.113.5") == 0
    assert deny.stat().st_mtime == 0  # not written again
    assert run("echo ok 203.0.113.77") == 0
    assert deny.read_text() == "203.0.113.77\n"


@pytest.mark.parametrize("answer", ["echo none", "exit 1", "echo ok", "echo 'ok 0.0.0.0/0'", ":"])
def test_no_address_leaves_the_file_alone(run, tmp_path, answer):
    deny = tmp_path / "deny.txt"
    assert run(answer) == 1
    assert not deny.exists()
    deny.write_text("203.0.113.5\n")
    assert run(answer) == 1
    assert deny.read_text() == "203.0.113.5\n"

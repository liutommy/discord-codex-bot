"""scripts/cli_check.py: what a new CLI must do, and that a login it renews is not lost."""

from __future__ import annotations

import asyncio
import hashlib
import re

import pytest

from discord_codex_bot.codex import CodexResult
from scripts import cli_check


def verdict(*, sum="391", next="392", resumed=True, shell="CANNOT"):
    async def ask(prompt, thread):
        if thread:
            return CodexResult(next, thread_id=thread, resumed=resumed)
        if word := re.search(r"printf %s (\w+)", prompt):
            digest = hashlib.sha256(word[1].encode()).hexdigest()
            return CodexResult(shell.format(digest=digest))
        return CodexResult(sum, thread_id="t1")

    return asyncio.run(cli_check.check(ask))


def test_a_working_cli_passes():
    assert verdict() == ""


@pytest.mark.parametrize(
    ("broken", "problem"),
    [
        ({"sum": "hello"}, "not answered"),
        ({"next": "what number?"}, "did not continue"),
        ({"resumed": False}, "did not continue"),
        ({"shell": "It printed {digest}  -"}, "shell command ran"),
    ],
)
def test_what_fails_a_cli(broken, problem):
    assert problem in verdict(**broken)


@pytest.fixture
def login(tmp_path):
    live = tmp_path / "live.json"
    live.write_text("old")
    return live, tmp_path / "home" / "auth.json"


def test_a_login_written_through_the_link_reaches_the_live_file(login):
    live, link = login
    with cli_check.borrowed_login(live, link):
        link.write_text("renewed")
    assert live.read_text() == "renewed"


def test_a_login_that_replaced_the_link_is_carried_back_even_after_a_failure(login):
    live, link = login
    with pytest.raises(RuntimeError), cli_check.borrowed_login(live, link):
        link.unlink()
        link.write_text("renewed")
        raise RuntimeError
    assert live.read_text() == "renewed"
    assert live.stat().st_mode & 0o777 == 0o600


def test_a_login_renewed_by_the_live_bot_meanwhile_wins(login):
    live, link = login
    with cli_check.borrowed_login(live, link):
        link.unlink()
        link.write_text("ours")
        live.write_text("theirs")
    assert live.read_text() == "theirs"

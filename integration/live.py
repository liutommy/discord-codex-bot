"""Settings and the Bot environment for the live Discord check, kept free of network calls so
tests/test_integration_live.py can check them in the regular run."""

from __future__ import annotations

import base64
import binascii
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from discord_codex_bot.config import DISCORD_ID

TOKEN = "DISCORD_TEST_BOT_TOKEN"
GUILD = "DISCORD_TEST_GUILD_ID"
CHANNEL = "DISCORD_TEST_CHANNEL_ID"
NAMES = (TOKEN, GUILD, CHANNEL)
# Set by the workflow once it has the secrets: a missing setting must fail the run there instead
# of skipping, as REQUIRE_CHROMIUM does for the browser tests.
REQUIRE = "REQUIRE_DISCORD_LIVE"


@dataclass(frozen=True)
class LiveSettings:
    # repr=False: a failing test or a log line must never show the token.
    token: str = field(repr=False)
    guild_id: int
    channel_id: int


def settings_from_env(env: Mapping[str, str]) -> LiveSettings | None:
    """None when none of the three is set (a fork, a local run); ValueError when only some are,
    or an ID is not a Discord ID, so a half-configured repository fails instead of skipping."""
    values = {name: env.get(name, "").strip() for name in NAMES}
    if not any(values.values()):
        return None
    if missing := [name for name, value in values.items() if not value]:
        raise ValueError(f"Missing live test setting(s): {', '.join(missing)}")
    for name in (GUILD, CHANNEL):
        if not DISCORD_ID.fullmatch(values[name]):
            raise ValueError(f"{name} is not a Discord ID")
    return LiveSettings(values[TOKEN], int(values[GUILD]), int(values[CHANNEL]))


def application_id(token: str) -> int:
    """The bot's ID, which a token's first segment holds as base64 text. The Bot reads
    DISCORD_APPLICATION_ID only to validate its config, so this saves a fourth secret."""
    head = token.split(".", 1)[0]
    try:
        decoded = base64.b64decode(head + "=" * (-len(head) % 4), altchars=b"-_", validate=True)
        text = decoded.decode("ascii")
    except (binascii.Error, UnicodeDecodeError):
        raise ValueError(f"{TOKEN} does not look like a bot token") from None
    if not DISCORD_ID.fullmatch(text):
        raise ValueError(f"{TOKEN} does not look like a bot token")
    return int(text)


def bot_env(settings: LiveSettings, state: Path, repo: Path) -> dict[str, str]:
    """The environment `load_config` reads for a live run: the test bot limited to the test
    guild and channel, state under `state`, the image's files taken from the checkout, and the
    sidecars a runner does not have switched off."""
    return {
        "DISCORD_TOKEN": settings.token,
        "DISCORD_APPLICATION_ID": str(application_id(settings.token)),
        "ALLOWED_GUILD_IDS": str(settings.guild_id),
        "ALLOWED_CHANNEL_IDS": str(settings.channel_id),
        "CODEX_HOME": str(state / "codex"),
        "CODEX_WORKSPACE": str(state / "workspace"),
        "CODEX_WORKSPACE_PLAIN": str(state / "workspace-plain"),
        "ATTACHMENT_DIR": str(state / "attachments"),
        "DATA_DIR": str(state / "data"),
        "CODEX_RULES": str(repo / "workspace" / "AGENTS.md"),
        "ROUTING_FILE": str(repo / "config" / "routing.json"),
        "APIS_FILE": str(repo / "config" / "apis.json"),
        "PERSONA_DIR": str(repo / "persona"),
        "PERMANENT_MEMORY_DIR": str(repo / "permanent"),
        "SEARCH_URL": "",
        "SANDBOX_URL": "",
    }


def run_marker(env: Mapping[str, str]) -> str:
    """Tags the messages one run posts, so a stray one in the test channel says where it came
    from."""
    run = env.get("GITHUB_RUN_ID", "").strip()
    attempt = env.get("GITHUB_RUN_ATTEMPT", "").strip() or "1"
    return (
        f"dcb-integration {run}.{attempt}"
        if run
        else f"dcb-integration local-{uuid.uuid4().hex[:8]}"
    )

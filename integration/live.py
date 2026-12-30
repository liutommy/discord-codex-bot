"""Settings and the Bot environment for the live Discord check, kept free of network calls so
tests/test_integration_live.py can check them in the regular run."""

from __future__ import annotations

import base64
import binascii
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from discord import Permissions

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
        # agy's usage reader would spawn a CLI the runner does not have.
        "AGY_USAGE_MINUTES": "0",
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


@dataclass(frozen=True)
class Need:
    """One channel permission the Bot uses: discord.Permissions' attribute, the name the
    Developer Portal and the role settings show, and what the Bot does with it."""

    flag: str
    label: str
    why: str


# What the Bot's code uses in an allowed channel (and the threads under it). The invite in the
# README asks for exactly these; the live preflight fails on a missing one and names it.
REQUIRED = (
    Need("view_channel", "View Channels", "see the allowed channels at all"),
    Need("send_messages", "Send Messages", "answers, reminders, tracking and wish notices"),
    Need("send_messages_in_threads", "Send Messages in Threads", "answers inside threads"),
    Need(
        "read_message_history",
        "Read Message History",
        "replying to the question, earlier turns, /summary, reactions, emoji backfill",
    ),
    Need("attach_files", "Attach Files", "images in answers and from /image"),
    Need("embed_links", "Embed Links", "previews of the fixed X / Facebook links"),
)
# Features that work without these, in a lesser form.
OPTIONAL = (
    Need(
        "manage_messages",
        "Manage Messages",
        "link cleaning replaces a links-only message (without it the clean links are appended)",
    ),
    Need(
        "manage_threads",
        "Manage Threads",
        "emoji backfill reads archived private threads it did not join",
    ),
)


def permission_value(needs: tuple[Need, ...]) -> int:
    """The `permissions=` number of an invite URL that grants `needs`."""
    return Permissions(**{need.flag: True for need in needs}).value


def permission_gaps(permissions: object) -> tuple[list[Need], list[Need]]:
    """(missing required, missing optional) for a discord.Permissions."""

    def missing(needs: tuple[Need, ...]) -> list[Need]:
        return [need for need in needs if not getattr(permissions, need.flag)]

    return missing(REQUIRED), missing(OPTIONAL)


def describe(needs: list[Need]) -> str:
    return "; ".join(f"{need.label} ({need.why})" for need in needs)

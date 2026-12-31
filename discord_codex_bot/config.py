from __future__ import annotations

import ipaddress
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import datafiles

DISCORD_ID = re.compile(r"^\d{17,20}$")
# Discord command names: lowercase, digits, hyphen; the prefix leaves room for "-remember" etc.
COMMAND_PREFIX = re.compile(r"^[a-z0-9][a-z0-9-]{0,19}$")
# Codex CLI value -> Codex UI label. Verified against `codex debug models` for gpt-6.2-sol
# (supported_reasoning_levels) and the request payload each value produces; re-verify on upgrade.
REASONING_EFFORTS = {
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra high",
    "max": "Max",
}


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def parse_id_set(value: str | None, name: str, *, required: bool = False) -> frozenset[int]:
    raw_ids = {part.strip() for part in (value or "").split(",") if part.strip()}
    if required and not raw_ids:
        raise ValueError(f"{name} must contain at least one Discord ID")
    if any(not DISCORD_ID.fullmatch(item) for item in raw_ids):
        raise ValueError(f"{name} contains an invalid Discord ID")
    return frozenset(int(item) for item in raw_ids)


IPNetwork = ipaddress.IPv4Network
# Ranges LINK_ALLOW_NETS may never open to the link fetcher: the host itself, LANs (the compose
# and sandbox networks live in 172.16/12), CGNAT, link-local (cloud metadata), multicast and
# class E. IPv4 only: a proxy's fake-IP range is IPv4, and an IPv6 net could smuggle any of
# these back in as a mapped or NAT64 address.
_NEVER_FETCH = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "224.0.0.0/3",
    )
)


def parse_allow_nets(value: str | None, name: str) -> tuple[IPNetwork, ...]:
    nets: list[IPNetwork] = []
    for part in (value or "").split(","):
        if not part.strip():
            continue
        try:
            net = ipaddress.ip_network(part.strip())
        except ValueError:
            raise ValueError(f"{name} contains an invalid network: {part.strip()}") from None
        if not isinstance(net, ipaddress.IPv4Network):
            raise ValueError(f"{name} takes IPv4 networks only: {net}")
        if any(net.overlaps(never) for never in _NEVER_FETCH):
            raise ValueError(f"{name} may not include loopback, LAN or link-local ranges: {net}")
        nets.append(net)
    return tuple(nets)


# The host's GPU queue holds one running item and at most 3 waiting (docs/image-service.md), so
# an item waits behind at most 3 others; by default its wait is capped at that many run times.
QUEUE_WAIT_FACTOR = 3


def _queue_wait(env: Mapping[str, str], prefix: str, run_default: int) -> int:
    """<prefix>_QUEUE_WAIT_SECONDS: how long an item may wait in the host's GPU queue before the
    Bot gives up on it, so a stuck service cannot hold a request forever. Default:
    QUEUE_WAIT_FACTOR times <prefix>_TIMEOUT_SECONDS."""
    run = _positive_int(env, f"{prefix}_TIMEOUT_SECONDS", run_default)
    return _positive_int(env, f"{prefix}_QUEUE_WAIT_SECONDS", QUEUE_WAIT_FACTOR * run)


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a positive integer") from error
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _bounded_int(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer between {low} and {high}") from error
    if not low <= value <= high:
        raise ValueError(f"{name} must be an integer between {low} and {high}")
    return value


def _command_prefix(env: Mapping[str, str]) -> str:
    value = env.get("COMMAND_PREFIX", "").strip() or "codex"
    if not COMMAND_PREFIX.fullmatch(value):
        raise ValueError("COMMAND_PREFIX must be 1-20 lowercase letters, digits or hyphens")
    return value


def _effort(
    env: Mapping[str, str], name: str = "CODEX_REASONING_EFFORT", default: str = "medium"
) -> str:
    value = env.get(name, "").strip() or default
    if value not in REASONING_EFFORTS:
        raise ValueError(f"{name} must be one of {', '.join(REASONING_EFFORTS)}")
    return value


def _boolean(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _jev_pick(env: Mapping[str, str]) -> str:
    value = env.get("JEV_PICK", "").strip().lower() or "shadow"
    if value not in ("off", "shadow", "on"):
        raise ValueError("JEV_PICK must be off, shadow or on")
    return value


def _bounded_float(
    env: Mapping[str, str], name: str, default: float, low: float, high: float
) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a number between {low} and {high}") from error
    if not low <= value <= high:
        raise ValueError(f"{name} must be a number between {low} and {high}")
    return value


@dataclass(frozen=True, slots=True)
class Config:
    discord_token: str
    application_id: int
    allowed_guild_ids: frozenset[int]
    allowed_channel_ids: frozenset[int]
    command_prefix: str
    codex_model: str
    codex_reasoning_effort: str
    codex_fallback_model: str
    codex_home: Path
    codex_workspace: Path
    codex_workspace_plain: Path
    codex_rules_path: Path
    codex_timeout_seconds: int
    max_prompt_chars: int
    max_response_chars: int
    max_queued_jobs: int
    attachment_dir: Path
    max_attachment_bytes: int
    max_attachments: int
    attachment_sweep_minutes: int
    thread_ttl_minutes: int
    harvest_interval_minutes: int
    memory_index_max_lines: int
    memory_index_max_bytes: int
    memory_user_max_bytes: int
    memory_guild_max_bytes: int
    memory_read_max_lines: int
    memory_read_max_bytes: int
    memory_search_max_matches: int
    memory_search_context_lines: int
    memory_recall_rounds: int
    output_style_path: Path
    permanent_memory_dir: Path
    data_dir: Path
    persona_dir: Path
    agy_home: Path
    agy_probe_model: str
    agy_settings_path: Path
    openrouter_api_key: str
    orcarouter_api_key: str
    local_llm_url: str
    local_llm_api_key: str
    local_llm_max_tokens: int
    local_llm_timeout_seconds: int
    local_llm_queue_wait_seconds: int
    local_llm_params: str  # a JSON object, validated at load (`local_params`)
    image_gen_url: str
    cardscan_url: str
    cardscan_timeout_seconds: int
    agent_vm_url: str
    # Sent only to the VM manager, as a Bearer token.
    agent_vm_secret: str = field(repr=False)
    agent_models: tuple[str, ...]
    # Sent only to the image service, as a Bearer token; never in a log line, a prompt or a
    # message.
    image_gen_api_key: str = field(repr=False)
    image_gen_timeout_seconds: int
    image_gen_queue_wait_seconds: int
    character_schema_path: Path
    lora_schema_path: Path
    alert_user_id: int
    alert_after_failures: int
    alert_cooldown_minutes: int
    alert_login_check_minutes: int
    search_url: str
    search_api: str
    search_api_key: str
    search_max_results: int
    remember_emoji_name: str
    backup_dir: Path | None
    backup_hour: int
    backup_keep_days: int
    log_dir: Path | None
    log_keep_days: int
    sandbox_url: str
    sandbox_timeout_seconds: int
    xsearch_url: str
    xsearch_timeout_seconds: int
    xsearch_sidecar_seconds: int
    x_tracking_interval_minutes: int
    default_model: str
    model_chain: tuple[str, ...]
    grok_dir: Path
    grok_history_chars: int
    grok_chat_max_weekly_percent: int
    agy_reserve_percent: int
    agy_usage_minutes: int
    jev_enabled: bool
    jev_url: str
    jev_model: str
    jev_timeout_seconds: float
    jev_min_confidence: float
    jev_pick: str  # off | shadow | on: whether Jev also picks the model (routing.JEV_PICK_MODES)
    jev_pick_min_probability: float
    routing_path: Path
    # Never in a repr, a log line or an error message; no child process is given it either
    # (codex._safe_environment and agy._environment are allowlists).
    typesafe_api_key: str = field(repr=False)
    apis_path: Path | None
    apis_max_chars: int
    openrouter_dir: Path
    openrouter_catalog_ttl_seconds: int
    openrouter_history_chars: int
    link_max_urls: int
    link_max_bytes: int
    link_max_chars: int
    link_timeout_seconds: int
    link_allow_nets: tuple[IPNetwork, ...]
    link_render_timeout_seconds: int
    link_screenshot_max_height: int
    link_preview_wait_seconds: float
    gemini_api_key: str
    gemini_model: str
    gemini_fallback_model: str
    gemini_timeout_seconds: int
    gemini_video_inline_max_bytes: int
    gemini_video_max_chars: int
    video_interim_after_seconds: float
    consolidate_hour: int
    consolidate_timezone: str
    consolidate_min_remaining_percent: int
    consolidate_max_input_bytes: int
    consolidate_schema_path: Path
    harvest_schema_path: Path
    digest_weekday: int
    digest_hour: int
    digest_days: int
    digest_user_schema_path: Path
    digest_guild_schema_path: Path
    tracking_enabled: bool
    tracking_db_path: Path
    tracking_interval_seconds: int
    tracking_min_remaining_percent: int
    tracking_classify_interval_minutes: int
    tracking_keep_days: int
    tracking_max_per_user: int
    tracking_schema_path: Path
    tracking_reasoning_effort: str
    emoji_enabled: bool
    emoji_db_path: Path
    emoji_backfill_days: int
    emoji_describe_hour: int
    emoji_describe_max: int
    emoji_schema_path: Path
    emoji_reply: bool
    youtube_api_key: str
    twitch_client_id: str
    twitch_client_secret: str
    # Member-visible link cleaning: extra user ids that may flip the per-guild switch,
    # on top of the server owner and guild admins (covers a delegated owner who does not hold
    # the Discord account that owns the server). The switch itself lives in SQLite, not here.
    linkclean_admin_ids: frozenset[int]


def _plain_http_url(value: str) -> bool:
    """A base URL the routers can append /models to: http(s), a host, nothing else."""
    try:
        url = urlsplit(value)
        url.port  # noqa: B018 — raises ValueError on a bad port
    except ValueError:
        return False
    return (
        url.scheme in ("http", "https")
        and bool(url.hostname)
        and url.username is None
        and url.password is None
        and not url.query
        and not url.fragment
        and not any(c.isspace() for c in value)
    )


def load_config(env: Mapping[str, str] | None = None) -> Config:
    values = os.environ if env is None else env
    application_id = _required(values, "DISCORD_APPLICATION_ID")
    if not DISCORD_ID.fullmatch(application_id):
        raise ValueError("DISCORD_APPLICATION_ID contains an invalid Discord ID")
    config = Config(
        discord_token=_required(values, "DISCORD_TOKEN"),
        application_id=int(application_id),
        allowed_guild_ids=parse_id_set(
            values.get("ALLOWED_GUILD_IDS"), "ALLOWED_GUILD_IDS", required=True
        ),
        allowed_channel_ids=parse_id_set(values.get("ALLOWED_CHANNEL_IDS"), "ALLOWED_CHANNEL_IDS"),
        command_prefix=_command_prefix(values),
        codex_model=values.get("CODEX_MODEL", "").strip() or "gpt-6.2-sol",
        codex_reasoning_effort=_effort(values),
        # Spare backend for spent ChatGPT quota or temporary Codex model capacity, written like a
        # stored model ("<backend>:<family>|<effort>"). Empty = report the failure instead.
        codex_fallback_model=values.get("CODEX_FALLBACK_MODEL", "agy:gemini-helium|medium").strip(),
        codex_home=Path(values.get("CODEX_HOME", "/var/lib/codex")),
        codex_workspace=Path(values.get("CODEX_WORKSPACE", "/workspace")),
        # Same rules without the operator persona; used when a member set a personal style.
        codex_workspace_plain=Path(values.get("CODEX_WORKSPACE_PLAIN", "/workspace-plain")),
        # The runtime rules half of AGENTS.md. The Bot composes the working directories from it
        # plus the persona at start-up, so the persona can change without rebuilding the image.
        codex_rules_path=Path(values.get("CODEX_RULES", "/opt/discord-codex/rules/AGENTS.md")),
        codex_timeout_seconds=_positive_int(values, "CODEX_TIMEOUT_SECONDS", 600),
        max_prompt_chars=_positive_int(values, "MAX_PROMPT_CHARS", 6_000),
        max_response_chars=_positive_int(values, "MAX_RESPONSE_CHARS", 12_000),
        max_queued_jobs=_positive_int(values, "MAX_QUEUED_JOBS", 10),
        attachment_dir=Path(values.get("ATTACHMENT_DIR", "/tmp/discord-codex")),
        max_attachment_bytes=_positive_int(values, "MAX_ATTACHMENT_BYTES", 8_000_000),
        max_attachments=_positive_int(values, "MAX_ATTACHMENTS", 4),
        attachment_sweep_minutes=_positive_int(values, "ATTACHMENT_SWEEP_MINUTES", 10),
        thread_ttl_minutes=_positive_int(values, "THREAD_TTL_MINUTES", 60),
        # Finished threads are distilled into the member's memory on this cadence.
        harvest_interval_minutes=_positive_int(values, "HARVEST_INTERVAL_MINUTES", 10),
        # Two-tier memory sized like Claude Code auto memory (index 200 lines / 25 KB).
        memory_index_max_lines=_positive_int(values, "MEMORY_INDEX_MAX_LINES", 200),
        memory_index_max_bytes=_positive_int(values, "MEMORY_INDEX_MAX_BYTES", 25_000),
        memory_user_max_bytes=_positive_int(values, "MEMORY_USER_MAX_BYTES", 50_000_000),
        memory_guild_max_bytes=_positive_int(values, "MEMORY_GUILD_MAX_BYTES", 200_000_000),
        # Read/search pages sized like pi's tool-output defaults (2000 lines / 50 KB).
        memory_read_max_lines=_positive_int(values, "MEMORY_READ_MAX_LINES", 2000),
        memory_read_max_bytes=_positive_int(values, "MEMORY_READ_MAX_BYTES", 50_000),
        memory_search_max_matches=_positive_int(values, "MEMORY_SEARCH_MAX_MATCHES", 50),
        memory_search_context_lines=_positive_int(values, "MEMORY_SEARCH_CONTEXT_LINES", 3),
        memory_recall_rounds=_positive_int(values, "MEMORY_RECALL_ROUNDS", 10),
        # Operator-written default output style, injected into every prompt when non-empty.
        output_style_path=Path(
            values.get("OUTPUT_STYLE_FILE", "/opt/discord-codex/output-style.md")
        ),
        # Operator-managed permanent memory (baked into the image, read-only for the Bot).
        permanent_memory_dir=Path(
            values.get("PERMANENT_MEMORY_DIR", "/opt/discord-codex/permanent")
        ),
        # Generated data (ClearURLs rules, LoL name tables) that data-refresh keeps current in
        # the generated-data volume; read-only here, reloaded when a file changes.
        data_dir=datafiles.data_dir(values),
        # Operator persona shipped in the image; an upload overrides it without touching this.
        persona_dir=Path(values.get("PERSONA_DIR", "/opt/discord-codex/persona")),
        # Antigravity CLI backend (second backend; members pick it per user with /<prefix>-model).
        agy_home=Path(values.get("AGY_HOME", "/home/node")),
        agy_probe_model=values.get("AGY_PROBE_MODEL", "").strip() or "gemini-helium-low",
        agy_settings_path=Path(
            values.get("AGY_SETTINGS_FILE", "/opt/discord-codex/agy-settings.json")
        ),
        # OpenRouter backend (third backend, free models only): no key = provider not offered.
        # Conversations are Bot-kept transcripts under OPENROUTER_DIR, replayed within a budget.
        openrouter_api_key=values.get("OPENROUTER_API_KEY", "").strip(),
        # OrcaRouter: same shape (OpenAI-compatible, free = -free ids); shares the transcript
        # dir, catalog TTL and history budget above.
        orcarouter_api_key=values.get("ORCAROUTER_API_KEY", "").strip(),
        # A local OpenAI-compatible server (llama-server, mlx_lm.server) as a third router: its
        # base URL ending in /v1; empty = not offered. The key is optional (sent only when set).
        local_llm_url=values.get("LOCAL_LLM_URL", "").strip(),
        local_llm_api_key=values.get("LOCAL_LLM_API_KEY", "").strip(),
        # Output cap sent with every local request: a reasoning model's thinking counts toward
        # it, and mlx_lm.server's own default (512) ends most long-prompt turns mid-thought.
        local_llm_max_tokens=_positive_int(values, "LOCAL_LLM_MAX_TOKENS", 8192),
        # A local model reads a long prompt slowly (about a minute for 12k tokens on an M4), so
        # it gets its own limit instead of CODEX_TIMEOUT_SECONDS.
        # It starts at the first streamed event that is not the host's queue notice: the local
        # model shares one GPU queue with image jobs (docs/image-service.md), and time spent
        # waiting there is not run time. Waiting has its own, generous cap.
        local_llm_timeout_seconds=_positive_int(values, "LOCAL_LLM_TIMEOUT_SECONDS", 1200),
        local_llm_queue_wait_seconds=_queue_wait(values, "LOCAL_LLM", 1200),
        # Sampling for the local model, merged into every request: a model's recommended values
        # live in its card, and mlx_lm.server ignores the model's generation_config.json.
        local_llm_params=values.get("LOCAL_LLM_PARAMS", "").strip(),
        # The image service on the host (docs/image-service.md), reached like the local model;
        # empty = no image generation. It owns the models and the prompt pipeline; the Bot owns
        # who may generate, how many, and delivery.
        image_gen_url=values.get("IMAGE_GEN_URL", "").strip(),
        # The Yu-Gi-Oh card recognition service on the host (docs/card-scan.md), reached like
        # the image service; empty = no <cardscan>. One scan is one image.
        cardscan_url=values.get("CARDSCAN_URL", "").strip(),
        cardscan_timeout_seconds=_bounded_int(values, "CARDSCAN_TIMEOUT_SECONDS", 90, 5, 600),
        # The manager of the members' VMs on the host (agentvm/README.md); empty = no
        # /<prefix>-agent. AGENT_MODELS is written like MODEL_CHAIN and takes Codex and agy.
        agent_vm_url=values.get("AGENT_VM_URL", "").strip(),
        agent_vm_secret=values.get("AGENT_VM_SECRET", "").strip(),
        agent_models=tuple(
            part.strip()
            for part in (
                values.get("AGENT_MODELS", "").strip() or "codex,agy:gemini-4-neon|medium"
            ).split(",")
            if part.strip()
        ),
        image_gen_api_key=values.get("IMAGE_GEN_API_KEY", "").strip(),
        # One job from leaving the GPU queue to the last image downloaded; the wait before has
        # its own cap.
        image_gen_timeout_seconds=_positive_int(values, "IMAGE_GEN_TIMEOUT_SECONDS", 1800),
        image_gen_queue_wait_seconds=_queue_wait(values, "IMAGE_GEN", 1800),
        # `/image character:` (characters.py): the judge's answers, candidate tags and a LoRA pick.
        character_schema_path=Path(
            values.get("CHARACTER_SCHEMA_FILE", "/opt/discord-codex/character-schema.json")
        ),
        lora_schema_path=Path(
            values.get("LORA_SCHEMA_FILE", "/opt/discord-codex/lora-schema.json")
        ),
        # Operator alerts by DM: repeated failures / lost login. Empty id = the application owner.
        alert_user_id=int(values.get("ALERT_USER_ID", "").strip() or 0),
        alert_after_failures=_positive_int(values, "ALERT_AFTER_FAILURES", 3),
        alert_cooldown_minutes=_positive_int(values, "ALERT_COOLDOWN_MINUTES", 30),
        alert_login_check_minutes=_positive_int(values, "ALERT_LOGIN_CHECK_MINUTES", 60),
        # Web search tool: a keyed API first (SEARCH_API=brave + key) when configured, then the
        # self-hosted SearXNG on the compose network. Empty SEARCH_URL disables the fallback.
        search_url=values.get("SEARCH_URL", "http://searxng:8080").strip(),
        search_api=values.get("SEARCH_API", "").strip().lower(),
        search_api_key=values.get("SEARCH_API_KEY", "").strip(),
        search_max_results=_bounded_int(values, "SEARCH_MAX_RESULTS", 5, 1, 10),
        # The 👍 "remember" button uses this custom emoji when the guild has one of that name.
        remember_emoji_name=values.get("REMEMBER_EMOJI_NAME", "114514").strip(),
        # Daily backup of the Bot's own state into a bind-mounted host dir; empty = off.
        backup_dir=Path(values["BACKUP_DIR"]) if values.get("BACKUP_DIR", "").strip() else None,
        backup_hour=_bounded_int(values, "BACKUP_HOUR", 3, 0, 23),
        backup_keep_days=_positive_int(values, "BACKUP_KEEP_DAYS", 14),
        # The Bot's own log into a bind-mounted host dir, rotated at local midnight and kept
        # for LOG_KEEP_DAYS. `docker logs` only ever holds the *current* container, so without
        # this a rebuild erases the evidence of any incident. Empty LOG_DIR = stderr only.
        log_dir=Path(values["LOG_DIR"]) if values.get("LOG_DIR", "").strip() else None,
        log_keep_days=_positive_int(values, "LOG_KEEP_DAYS", 14),
        # Sandbox sidecar for <run> snippets; empty SANDBOX_URL = the tool is not offered.
        sandbox_url=values.get("SANDBOX_URL", "http://sandbox:8070").strip(),
        sandbox_timeout_seconds=_bounded_int(values, "SANDBOX_TIMEOUT_SECONDS", 30, 1, 120),
        # X lookup sidecar (xsearch/): Grok Build on the operator's Grok subscription, reading X
        # through xAI's server-side X search. Empty = off (X links use fxtwitter alone, and X
        # accounts cannot be tracked).
        xsearch_url=values.get("XSEARCH_URL", "").strip(),
        # Longer than the sidecar's own queue wait (30 s) plus session timeout (180 s), so the
        # Bot does not give up on a lookup the sidecar is still going to run.
        xsearch_timeout_seconds=_bounded_int(values, "XSEARCH_TIMEOUT_SECONDS", 240, 10, 600),
        # How long the sidecar may take to answer one lookup: its queue wait plus its session
        # timeout (the xsearch service's XSEARCH_QUEUE_WAIT_SECONDS + XSEARCH_TIMEOUT_SECONDS,
        # 30 + 180 by default — change this with them). A lookup keeps this much of its deadline
        # for the request and spends only the rest waiting for its turn.
        xsearch_sidecar_seconds=_bounded_int(values, "XSEARCH_SIDECAR_SECONDS", 210, 10, 1200),
        # Each check of an X account is one Grok session on the subscription, so X sources are
        # fetched on their own, slower clock than TRACKING_INTERVAL_MINUTES.
        x_tracking_interval_minutes=_positive_int(values, "X_TRACKING_INTERVAL_MINUTES", 60),
        # The model a member gets until they pick one, written like a stored choice
        # ("<backend>:<model>|<effort>"). Empty = Codex at CODEX_REASONING_EFFORT, as before.
        default_model=values.get("DEFAULT_MODEL", "").strip(),
        # Where a turn goes when its backend cannot answer (quota, overload, login, outage): the
        # entries after the member's backend, in order. Empty = the single CODEX_FALLBACK_MODEL.
        model_chain=tuple(
            part.strip() for part in values.get("MODEL_CHAIN", "").split(",") if part.strip()
        ),
        grok_dir=Path(
            values.get("GROK_DIR", "").strip()
            or str(Path(values.get("CODEX_HOME", "/var/lib/codex")) / "grok")
        ),
        # Grok spends plan quota per session, and replayed history is part of every session.
        grok_history_chars=_positive_int(values, "GROK_HISTORY_CHARS", 60_000),
        # Chat and X lookups share Grok's weekly quota: past this share, chat skips Grok and the
        # rest is left to X lookups. 100 = no reserve. The reserve shrinks as the weekly reset
        # nears (quota.reserve_percent): within a day of it, chat may use it all.
        grok_chat_max_weekly_percent=_bounded_int(
            values, "GROK_CHAT_MAX_WEEKLY_PERCENT", 80, 1, 100
        ),
        # agy's Claude pool is shared with the account's other users: this
        # share is left to them, shrinking the same way. agy's /usage is read this often (0 =
        # never; a spent pool is still skipped once agy reports it).
        agy_reserve_percent=_bounded_int(values, "AGY_RESERVE_PERCENT", 20, 0, 100),
        agy_usage_minutes=_bounded_int(values, "AGY_USAGE_MINUTES", 10, 0, 1440),
        # Routing (Jev, TypeSafe's hosted decision model): a member who never chose a model with
        # /<prefix>-model gets one picked per message from config/routing.json (baked in).
        jev_enabled=_boolean(values, "JEV_ENABLED"),
        jev_url=values.get("JEV_URL", "").strip() or "https://api.typesafe.ai/v1/systemone",
        jev_model=values.get("JEV_MODEL", "").strip() or "jev-1.13.0",
        jev_timeout_seconds=_bounded_float(values, "JEV_TIMEOUT_SECONDS", 1.0, 0.1, 30.0),
        jev_min_confidence=_bounded_float(values, "JEV_MIN_CONFIDENCE", 0.3, 0.0, 1.0),
        # Jev also picks the answering model from routing.json's candidates: off asks nothing,
        # shadow asks and logs the pick while the table still routes, on routes by the pick.
        jev_pick=_jev_pick(values),
        jev_pick_min_probability=_bounded_float(values, "JEV_PICK_MIN_PROBABILITY", 0.3, 0.0, 1.0),
        routing_path=Path(values.get("ROUTING_FILE", "/opt/discord-codex/routing.json")),
        typesafe_api_key=values.get("TYPESAFE_API_KEY", "").strip(),
        # Registered data APIs the model may call with <api/> (config/apis.json baked in).
        apis_path=Path(values.get("APIS_FILE", "/opt/discord-codex/apis.json")),
        apis_max_chars=_positive_int(values, "APIS_MAX_CHARS", 60_000),  # schedules are long
        openrouter_dir=Path(
            values.get("OPENROUTER_DIR", "").strip()
            or str(Path(values.get("CODEX_HOME", "/var/lib/codex")) / "openrouter")
        ),
        openrouter_catalog_ttl_seconds=_positive_int(
            values, "OPENROUTER_CATALOG_TTL_SECONDS", 3600
        ),
        openrouter_history_chars=_positive_int(values, "OPENROUTER_HISTORY_CHARS", 60_000),
        # Bot-side link fetching (all backends): URLs in a message are fetched into the prompt and
        # the model may ask for more with <fetch url/>. Public addresses only.
        link_max_urls=_positive_int(values, "LINK_MAX_URLS", 3),
        link_max_bytes=_positive_int(values, "LINK_MAX_BYTES", 2_000_000),
        link_max_chars=_positive_int(values, "LINK_MAX_CHARS", 20_000),
        link_timeout_seconds=_positive_int(values, "LINK_TIMEOUT_SECONDS", 15),
        # Extra networks the public-address guard lets through, for a host whose DNS answers
        # with fake IPs from a proxy range (198.18.0.0/15). Empty = public addresses only.
        link_allow_nets=parse_allow_nets(values.get("LINK_ALLOW_NETS"), "LINK_ALLOW_NETS"),
        # Chromium fallback (bot-challenge / client-rendered pages) and on-demand page screenshots.
        link_render_timeout_seconds=_positive_int(values, "LINK_RENDER_TIMEOUT_SECONDS", 40),
        link_screenshot_max_height=_positive_int(values, "LINK_SCREENSHOT_MAX_HEIGHT", 4000),
        # Discord attaches link embeds shortly after a message; wait this long once for them.
        link_preview_wait_seconds=_positive_int(values, "LINK_PREVIEW_WAIT_SECONDS", 2),
        # Gemini free tier as a video-understanding tool (no billing): empty key = disabled.
        gemini_api_key=values.get("GEMINI_API_KEY", "").strip(),
        # Lite first: it writes clean descriptions (the thinking model leaks its reasoning into
        # the text); the fuller model is the fallback when lite errors or refuses.
        gemini_model=values.get("GEMINI_MODEL", "").strip() or "gemini-3.1-flash-lite",
        gemini_fallback_model=values.get("GEMINI_FALLBACK_MODEL", "").strip()
        or "gemini-flash-latest",
        gemini_timeout_seconds=_positive_int(values, "GEMINI_TIMEOUT_SECONDS", 180),
        gemini_video_inline_max_bytes=_positive_int(
            values, "GEMINI_VIDEO_INLINE_MAX_BYTES", 12_000_000
        ),
        gemini_video_max_chars=_positive_int(values, "GEMINI_VIDEO_MAX_CHARS", 4000),
        # A video whose understanding runs past this gets a "still working" interim reply.
        video_interim_after_seconds=_positive_int(values, "VIDEO_INTERIM_AFTER_SECONDS", 8),
        # Daily memory consolidation: every scope of every guild, gated on 5h quota remaining.
        consolidate_hour=_bounded_int(values, "CONSOLIDATE_HOUR", 2, 0, 23),
        consolidate_timezone=values.get("CONSOLIDATE_TIMEZONE", "").strip() or "Asia/Taipei",
        # 0 = no gate: a spent subscription now falls back to CODEX_FALLBACK_MODEL instead of
        # failing, so holding quota back from the nightly job only delays it for no gain. Raise
        # it again to keep that much of the five-hour window for members' own questions.
        consolidate_min_remaining_percent=_bounded_int(
            values, "CONSOLIDATE_MIN_REMAINING_PERCENT", 0, 0, 100
        ),
        consolidate_max_input_bytes=_positive_int(values, "CONSOLIDATE_MAX_INPUT_BYTES", 100_000),
        consolidate_schema_path=Path(
            values.get("CONSOLIDATE_SCHEMA_FILE", "/opt/discord-codex/consolidate-schema.json")
        ),
        harvest_schema_path=Path(
            values.get("HARVEST_SCHEMA_FILE", "/opt/discord-codex/harvest-schema.json")
        ),
        # Weekly digest (digest.py): inferred personal notes and server notes from the last
        # DIGEST_DAYS of conversations, on DIGEST_WEEKDAY (0 = Monday … 6 = Sunday, -1 = off) at
        # DIGEST_HOUR in CONSOLIDATE_TIMEZONE, before that night's consolidation.
        digest_weekday=_bounded_int(values, "DIGEST_WEEKDAY", 6, -1, 6),
        digest_hour=_bounded_int(values, "DIGEST_HOUR", 1, 0, 23),
        digest_days=_bounded_int(values, "DIGEST_DAYS", 7, 1, 30),
        digest_user_schema_path=Path(
            values.get("DIGEST_USER_SCHEMA_FILE", "/opt/discord-codex/digest-user-schema.json")
        ),
        digest_guild_schema_path=Path(
            values.get("DIGEST_GUILD_SCHEMA_FILE", "/opt/discord-codex/digest-guild-schema.json")
        ),
        # Optional social-source tracking. Provider credentials stay in the Bot process; Codex
        # child processes receive the allowlisted environment from codex._safe_environment.
        tracking_enabled=_boolean(values, "TRACKING_ENABLED"),
        tracking_db_path=Path(
            values.get("TRACKING_DB_FILE", "").strip()
            or str(Path(values.get("CODEX_HOME", "/var/lib/codex")) / "tracking.sqlite3")
        ),
        tracking_interval_seconds=_positive_int(values, "TRACKING_INTERVAL_MINUTES", 15) * 60,
        # 0 = no gate, for the same reason as CONSOLIDATE_MIN_REMAINING_PERCENT above.
        tracking_min_remaining_percent=_bounded_int(
            values, "TRACKING_MIN_REMAINING_PERCENT", 0, 0, 100
        ),
        # Fetching every source stays on TRACKING_INTERVAL_MINUTES because HTTP is free; this is
        # how often a single watch may spend a classification, which is what costs quota. Each
        # watch stores its own and members can change it in words.
        tracking_classify_interval_minutes=_positive_int(
            values, "TRACKING_CLASSIFY_INTERVAL_MINUTES", 60
        ),
        # How long the judgement history is kept. Items themselves are never deleted — their
        # (source, external_id) row is what stops old content being seen as new again.
        tracking_keep_days=_positive_int(values, "TRACKING_KEEP_DAYS", 90),
        tracking_max_per_user=_positive_int(values, "TRACKING_MAX_PER_USER", 10),
        tracking_schema_path=Path(
            values.get("TRACKING_SCHEMA_FILE", "/opt/discord-codex/tracking-schema.json")
        ),
        tracking_reasoning_effort=_effort(values, "TRACKING_REASONING_EFFORT", "high"),
        # Custom emoji understanding (emoji.py): samples, backfill, daily descriptions.
        emoji_enabled=_boolean(values, "EMOJI_ENABLED"),
        emoji_db_path=Path(
            values.get("EMOJI_DB_FILE", "").strip()
            or str(Path(values.get("CODEX_HOME", "/var/lib/codex")) / "emoji.sqlite3")
        ),
        emoji_backfill_days=_bounded_int(values, "EMOJI_BACKFILL_DAYS", 90, 0, 3650),
        emoji_describe_hour=_bounded_int(values, "EMOJI_DESCRIBE_HOUR", 4, -1, 23),
        emoji_describe_max=_bounded_int(values, "EMOJI_DESCRIBE_MAX", 50, 1, 1000),
        emoji_schema_path=Path(
            values.get("EMOJI_SCHEMA_FILE", "/opt/discord-codex/emoji-schema.json")
        ),
        # Answers may use the server's emoji (`:name:` → `<:name:id>`); off on its own.
        emoji_reply=_boolean(values, "EMOJI_REPLY"),
        youtube_api_key=values.get("YOUTUBE_API_KEY", "").strip(),
        twitch_client_id=values.get("TWITCH_CLIENT_ID", "").strip(),
        twitch_client_secret=values.get("TWITCH_CLIENT_SECRET", "").strip(),
        linkclean_admin_ids=parse_id_set(values.get("LINKCLEAN_ADMIN_IDS"), "LINKCLEAN_ADMIN_IDS"),
    )
    if config.xsearch_url and config.xsearch_sidecar_seconds > config.xsearch_timeout_seconds:
        # The reservation comes out of the deadline: larger, and a lookup would be sent with
        # less time than the sidecar may take, then given up on while its session runs on.
        raise ValueError("XSEARCH_SIDECAR_SECONDS must not exceed XSEARCH_TIMEOUT_SECONDS")
    if config.jev_enabled and not config.typesafe_api_key:
        raise ValueError("JEV_ENABLED needs TYPESAFE_API_KEY")
    if config.jev_enabled and not config.jev_url.startswith("https://"):
        raise ValueError("JEV_URL must be an https:// URL")  # the key travels with every call
    if config.local_llm_url and not _plain_http_url(config.local_llm_url):
        raise ValueError(
            "LOCAL_LLM_URL must be an http:// or https:// URL with a host and no credentials, "
            "query or fragment"
        )
    if config.image_gen_url and not _plain_http_url(config.image_gen_url):
        raise ValueError(
            "IMAGE_GEN_URL must be an http:// or https:// URL with a host and no credentials, "
            "query or fragment"
        )
    if config.cardscan_url and not _plain_http_url(config.cardscan_url):
        raise ValueError(
            "CARDSCAN_URL must be an http:// or https:// URL with a host and no credentials, "
            "query or fragment"
        )
    if config.agent_vm_url:
        if not _plain_http_url(config.agent_vm_url):
            raise ValueError(
                "AGENT_VM_URL must be an http:// or https:// URL with a host and no credentials, "
                "query or fragment"
            )
        if not config.agent_vm_secret:
            raise ValueError("AGENT_VM_URL needs AGENT_VM_SECRET")
    if any(entry != "codex" and not entry.startswith("agy:") for entry in config.agent_models):
        raise ValueError("AGENT_MODELS takes codex and agy:<family>|<effort> only")
    local_params(config)  # a malformed value stops the start, not each local request
    return config


def local_params(config: Config) -> dict:
    """LOCAL_LLM_PARAMS as a dict (empty when unset). Keys the Bot sets itself (model, messages,
    stream, max_tokens) are refused: the value tunes sampling, not the request."""
    if not config.local_llm_params:
        return {}
    try:
        params = json.loads(config.local_llm_params)
    except json.JSONDecodeError as error:
        raise ValueError(f"LOCAL_LLM_PARAMS is not valid JSON: {error}") from None
    if not isinstance(params, dict):
        raise ValueError("LOCAL_LLM_PARAMS must be a JSON object")
    reserved = sorted(set(params) & {"model", "messages", "stream", "max_tokens"})
    if reserved:
        raise ValueError(f"LOCAL_LLM_PARAMS may not set {', '.join(reserved)}")
    return params

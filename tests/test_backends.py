from pathlib import Path

import pytest

from discord_codex_bot import backends
from discord_codex_bot.agy import parse_stream
from discord_codex_bot.backends import (
    AGY,
    AGY_FAMILIES,
    CODEX,
    choices,
    fallback_target,
    parse_choice,
    resolve,
)
from discord_codex_bot.memory import MemoryLimits, MemoryStore
from discord_codex_bot.threads import ThreadStore

LIMITS = MemoryLimits(200, 25_000, 50_000_000, 200_000_000, 2000, 50_000, 50, 3)


async def test_run_batch_moves_to_the_spare_backend_when_the_quota_is_spent(
    config, monkeypatch
) -> None:
    from discord_codex_bot import agy as agy_module
    from discord_codex_bot import codex as codex_module
    from discord_codex_bot.backends import run_batch
    from discord_codex_bot.codex import CodexResult, CodexUsageLimit

    seen: dict[str, object] = {}

    async def spent(*_args, **_kw):
        raise CodexUsageLimit("You've hit your usage limit.")

    async def spare(prompt, cfg, model, **kw):
        seen["model"], seen["schema"], seen["plain"] = model, kw.get("schema"), kw.get("plain")
        return CodexResult("備援結果")

    monkeypatch.setattr(codex_module, "run_codex", spent)
    monkeypatch.setattr(agy_module, "run_agy", spare)
    assert await run_batch("classify", config, schema=Path("/s.json")) == "備援結果"
    # The batch keeps its structured-output contract on the spare backend, in its own workspace.
    assert seen["model"] == "gemini-helium-medium"
    assert seen["schema"] == Path("/s.json") and seen["plain"] is True


async def test_run_batch_moves_to_the_spare_backend_when_codex_is_overloaded(
    config, monkeypatch
) -> None:
    from discord_codex_bot import agy as agy_module
    from discord_codex_bot import codex as codex_module
    from discord_codex_bot.backends import run_batch
    from discord_codex_bot.codex import CodexResult, CodexServerOverloaded

    seen: dict[str, object] = {}

    async def overloaded(*_args, **_kw):
        raise CodexServerOverloaded("Selected model is at capacity.")

    async def spare(prompt, cfg, model, **kw):
        seen["model"], seen["plain"] = model, kw.get("plain")
        return CodexResult("滿載備援結果")

    monkeypatch.setattr(codex_module, "run_codex", overloaded)
    monkeypatch.setattr(agy_module, "run_agy", spare)
    assert await run_batch("classify", config, isolated=True) == "滿載備援結果"
    assert seen == {"model": "gemini-helium-medium", "plain": True}


async def test_run_batch_tries_the_spares_in_order(config, monkeypatch) -> None:
    """A list of spares: one under its reserve or failing is skipped for the next."""
    from discord_codex_bot import agy as agy_module
    from discord_codex_bot import codex as codex_module
    from discord_codex_bot.backends import run_batch
    from discord_codex_bot.codex import CodexResult, CodexUsageLimit

    tried: list[str] = []

    async def spent(*_args, **_kw):
        raise CodexUsageLimit("You've hit your usage limit.")

    def pool(model, pools=None):
        if model == "argon":
            raise agy_module.AgyUnavailable("agy pool argon is under its reserve or spent")

    async def spare(prompt, cfg, model, **kw):
        tried.append(model)
        if model == "opus":
            raise RuntimeError("broken answer")
        return CodexResult(f"answer from {model}")

    monkeypatch.setattr(codex_module, "run_codex", spent)
    monkeypatch.setattr(agy_module, "check_pool", pool)
    monkeypatch.setattr(agy_module, "run_agy", spare)
    spares = ("argon", "opus", "sonnet", "flash")
    assert await run_batch("judge", config, spare=spares) == "answer from sonnet"
    assert tried == ["opus", "sonnet"]
    # Negative control: when every spare fails, the last failure is reported.
    with pytest.raises(RuntimeError):
        await run_batch("judge", config, spare=("argon", "opus"))


@pytest.mark.parametrize(
    ("errors", "outcome", "calls"),
    [
        # a dropped connection is tried once more, and the second answer is the result
        (["network"], "第二次的結果", 2),
        # dropped twice: the second failure is reported as it is, with no third try
        (["network", "network"], "network", 2),
        # any other agy failure is not retried
        (["quota"], "quota", 1),
    ],
)
async def test_run_batch_retries_a_dropped_agy_connection_once(
    config, monkeypatch, caplog, errors, outcome, calls
) -> None:
    import logging

    from discord_codex_bot import agy as agy_module
    from discord_codex_bot import codex as codex_module
    from discord_codex_bot.agy import AgyNetworkError, AgyUnavailable
    from discord_codex_bot.backends import run_batch
    from discord_codex_bot.codex import CodexResult, CodexUsageLimit

    caplog.set_level(logging.INFO, logger="discord_codex_bot.backends")
    raised = {
        "network": AgyNetworkError("agy exited with code 3: ERROR: There was a network issue"),
        "quota": AgyUnavailable("agy exited with code 1: resource exhausted"),
    }
    queue = [raised[name] for name in errors]
    seen = []

    async def spent(*_args, **_kw):
        raise CodexUsageLimit("You've hit your usage limit.")

    async def spare(prompt, cfg, model, **kw):
        seen.append((prompt, kw.get("schema"), kw.get("resume", "")))
        if queue:
            raise queue.pop(0)
        return CodexResult("第二次的結果")

    monkeypatch.setattr(codex_module, "run_codex", spent)
    monkeypatch.setattr(agy_module, "run_agy", spare)
    if outcome == "第二次的結果":
        assert await run_batch("classify", config, schema=Path("/s.json")) == outcome
        assert "agy batch retry succeeded" in caplog.text
    else:
        with pytest.raises(AgyUnavailable, match=outcome if outcome != "quota" else "exhausted"):
            await run_batch("classify", config, schema=Path("/s.json"))
        assert ("agy batch retry failed too" in caplog.text) == (outcome == "network")
    assert len(seen) == calls
    # the retry is the same request from the start: same prompt and schema, no resume
    assert all(call == ("classify", Path("/s.json"), "") for call in seen)


def test_a_dropped_connection_is_told_apart_from_other_failures() -> None:
    from discord_codex_bot.agy import NETWORK

    assert NETWORK.search("ERROR: There was a network issue connecting to the server")
    assert not NETWORK.search("RESOURCE_EXHAUSTED: quota")


async def test_run_batch_reports_the_failure_when_there_is_no_spare(config, monkeypatch) -> None:
    from dataclasses import replace

    from discord_codex_bot import codex as codex_module
    from discord_codex_bot.backends import run_batch
    from discord_codex_bot.codex import CodexUsageLimit

    async def spent(*_args, **_kw):
        raise CodexUsageLimit("spent")

    monkeypatch.setattr(codex_module, "run_codex", spent)
    with pytest.raises(CodexUsageLimit):
        await run_batch("x", replace(config, codex_fallback_model=""))


def test_fallback_target_refuses_codex_and_carries_its_own_effort() -> None:
    spare = fallback_target("agy:gemini-helium|medium", "gpt-5.6-luna", "high")
    assert spare.backend == AGY and spare.model == "gemini-helium-medium"
    # No stored effort: the operator default applies.
    assert fallback_target("agy:gemini-helium", "gpt-5.6-luna", "low").model == (
        "gemini-helium-low"
    )
    assert fallback_target("", "gpt-5.6-luna", "high") is None
    # Codex cannot stand in for its own outage — including via an unknown value, which
    # parse_choice maps back onto Codex.
    assert fallback_target("codex:gpt-5.6-luna", "gpt-5.6-luna", "high") is None
    assert fallback_target("agy:no-such-model", "gpt-5.6-luna", "high") is None


def test_choices_cover_codex_and_every_agy_slug() -> None:
    all_choices = choices("gpt-5.6-luna")
    assert all_choices[0].value == "codex:gpt-5.6-luna" and all_choices[0].backend == CODEX
    assert {c.family for c in all_choices if c.backend == AGY} == set(AGY_FAMILIES)
    assert len(all_choices) <= 25  # Discord's per-option choice cap
    assert parse_choice("agy:claude-opus-5-5", "gpt-5.6-luna").backend == AGY
    # gone from agy: a stored choice of one means the default, never an invalid model
    for gone in ("claude-opus-4-6", "claude-sonnet-4-6", "gemini-3.7-flash", "gemini-3.1-pro"):
        assert parse_choice(f"agy:{gone}", "gpt-5.6-luna").value == "codex:gpt-5.6-luna"
    assert parse_choice("agy:gemini-helium-high", "gpt-5.6-luna").family == "gemini-helium"
    assert parse_choice("agy:no-such-model", "gpt-5.6-luna").value == "codex:gpt-5.6-luna"
    assert parse_choice("", "gpt-5.6-luna").backend == CODEX


def test_effort_maps_onto_legal_agy_slugs() -> None:
    helium = parse_choice("agy:gemini-helium", "gpt-5.6-luna")
    assert resolve(helium, "medium").model == "gemini-helium-medium"
    assert resolve(helium, "xhigh").model == "gemini-helium-xhigh"
    assert resolve(helium, "max") == resolve(helium, "xhigh")  # capped at the family's top
    neon = parse_choice("agy:gemini-4-neon", "gpt-5.6-luna")
    assert neon.backend == AGY and neon.label == "Gemini 4 Neon"
    assert resolve(neon, "low").model == "gemini-4-neon-low"
    assert resolve(neon, "medium").model == "gemini-4-neon-medium"
    assert resolve(neon, "max").model == "gemini-4-neon-xhigh"  # the family's top
    for family in ("claude-sonnet-5-5", "claude-opus-5-5"):
        claude = parse_choice(f"agy:{family}", "gpt-5.6-luna")
        assert resolve(claude, "medium").model == f"{family}-medium"
        assert resolve(claude, "max").model == f"{family}-high"
    codex = parse_choice("codex:gpt-5.6-luna", "gpt-5.6-luna")
    assert resolve(codex, "xhigh").effort == "xhigh" and resolve(codex, "xhigh").backend == CODEX


def test_member_model_choice_is_stored_per_guild(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path, LIMITS)
    assert store.get_model(1, 2) == ""
    store.set_model(1, 2, "agy:gemini-helium-high")
    assert store.get_model(1, 2) == "agy:gemini-helium-high" and store.get_model(2, 2) == ""
    assert store.clear_model(1, 2) and not store.clear_model(1, 2)


def test_threads_never_cross_backends(tmp_path: Path) -> None:
    store = ThreadStore(tmp_path / "t.json", ttl_seconds=600, version="v1")
    key = ThreadStore.key(1, 2, 3)
    store.remember(key, "codex-thread", message_id=5, plain=False, model="codex:gpt-5.6-luna")
    assert store.current(key, plain=False, model="codex:gpt-5.6-luna") == "codex-thread"
    assert store.current(key, plain=False, model="agy:claude-sonnet-4-6") == ""
    assert store.by_message(5, plain=False, model="agy:claude-sonnet-4-6") == ""


def test_parse_stream_reads_result_event() -> None:
    out = "\n".join(
        (
            '{"event":"init","conversation_id":"abc","cwd":"/w"}',
            '{"event":"step_update","step_update":{}}',
            '{"event":"result","result":{"conversation_id":"abc","status":"SUCCESS","response":"OK\\n"}}',
        )
    )
    assert parse_stream(out) == ("abc", "OK\n", "")
    failed = '{"event":"result","result":{"conversation_id":"abc","status":"ERROR","error":"boom"}}'
    assert parse_stream(failed)[2] == "ERROR: boom"


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("agy:gemini-3.8-flash", ("agy:gemini-helium", "")),
        ("agy:gemini-3.8-flash|low", ("agy:gemini-helium", "low")),
        ("agy:gemini-3.8-flash-high", ("agy:gemini-helium-high", "")),
        ("agy:gemini-4-neon|medium", ("agy:gemini-4-neon", "medium")),
    ],
)
def test_split_stored_reads_a_replaced_family_as_its_successor(stored, expected):
    assert backends.split_stored(stored) == expected


def test_a_setting_saved_as_flash_runs_on_helium():
    choice = backends.parse_choice("agy:gemini-3.8-flash|medium", "gpt-x")
    assert choice.value == "agy:gemini-helium"
    assert backends.resolve(choice, "medium").model == "gemini-helium-medium"
    slug = backends.parse_choice("agy:gemini-3.8-flash-high", "gpt-x")
    assert slug.value == "agy:gemini-helium"


def test_a_route_saved_as_flash_is_not_retired():
    from discord_codex_bot import routing

    assert not routing.retired("agy:gemini-3.8-flash|low")
    assert routing.resolved("agy:gemini-3.8-flash|low", "gpt-x").model == "gemini-helium-low"


@pytest.mark.parametrize(
    ("stored", "now"),
    [
        ("agy:gemini-3.8-flash|low", "agy:gemini-helium|medium"),
        ("agy:gemini-4-hydrogen|low", "agy:gemini-helium|medium"),
        ("agy:gemini-4-hydrogen|high", "agy:gemini-helium|high"),
        ("agy:gemini-4-argon|medium", "agy:gemini-4-neon|medium"),
        ("codex|low", "codex|low"),
        ("grok:grok-4.7|low", "grok:grok-4.7|low"),
        ("codex:gpt-5.6-luna|high", "codex:gpt-5.6-luna|high"),
        ("local:m", "local:m"),
    ],
)
def test_a_running_conversation_is_not_left_below_the_table(stored, now):
    from discord_codex_bot import routing

    route = routing.Route.from_dict({"entry": stored, "band": "L", "kind": "text"})
    assert route.entry == now
    table = routing.load_table(Path("config/routing.json"))
    assert routing.decide(table, "chat", "L", route)[0].entry == now


def test_a_member_s_own_hydrogen_stays():
    assert backends.split_stored("agy:gemini-4-hydrogen|low") == ("agy:gemini-4-hydrogen", "low")


def test_a_thread_saved_on_flash_resumes_on_helium(tmp_path: Path) -> None:
    path = tmp_path / "t.json"
    key = ThreadStore.key(1, 2, 3)
    ThreadStore(path, ttl_seconds=600, version="v1").remember(
        key, "agy-thread", message_id=5, model="agy:gemini-3.8-flash"
    )
    store = ThreadStore(path, ttl_seconds=600, version="v1")
    assert store.current(key, model="agy:gemini-helium") == "agy-thread"
    assert store.by_message(5, model="agy:gemini-helium") == "agy-thread"
    assert store.current(key, model="agy:gemini-4-neon") == ""

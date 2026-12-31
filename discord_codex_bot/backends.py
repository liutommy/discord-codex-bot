from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

LOGGER = logging.getLogger(__name__)
CODEX = "codex"
AGY = "agy"
GROK = "grok"
OPENROUTER = "openrouter"
ORCAROUTER = "orcarouter"
LOCAL = "local"  # a local OpenAI-compatible server (llama-server, mlx_lm.server)
# OpenAI-compatible routers: any model id is a valid choice value; the live catalog decides
# what the autocomplete offers. Members store "<backend>:<model id>".
ROUTER_BACKENDS = (OPENROUTER, ORCAROUTER, LOCAL)
ROUTER_LABELS = {OPENROUTER: "OpenRouter", ORCAROUTER: "OrcaRouter", LOCAL: "地端模型"}
# What a member reads for each backend (/status, the fallback line).
BACKEND_LABELS = {CODEX: "Codex", GROK: "Grok", AGY: "Antigravity", **ROUTER_LABELS}

# agy bakes the reasoning effort into the model slug (`-high/-medium/-low`); `--effort` is only
# accepted when it repeats that suffix. Members therefore pick a *family* here and the shared
# `effort` option is mapped onto a legal slug per family.
# family value -> (label, {effort: slug})  — an effort missing from the map falls back to the
# family's strongest listed level (xhigh/max become high for Claude; the Gemini families have
# xhigh, so max becomes xhigh there). Every family must be in `agy models`: agy refuses any other
# with an error that does not fall back. Argon and gpt-oss left it by 2026-12-31 (see RENAMED).
AGY_FAMILIES: dict[str, tuple[str, dict[str, str]]] = {
    "gemini-4-neon": (
        "Gemini 4 Neon",
        {lvl: f"gemini-4-neon-{lvl}" for lvl in ("low", "medium", "high", "xhigh")},
    ),
    "gemini-helium": (
        "Gemini Helium",
        {lvl: f"gemini-helium-{lvl}" for lvl in ("low", "medium", "high", "xhigh")},
    ),
    "gemini-4-hydrogen": (
        "Gemini 4 Hydrogen",
        {lvl: f"gemini-4-hydrogen-{lvl}" for lvl in ("low", "medium", "high", "xhigh")},
    ),
    "claude-sonnet-5-5": (
        "Claude Sonnet 5.5",
        {lvl: f"claude-sonnet-5-5-{lvl}" for lvl in ("low", "medium", "high")},
    ),
    "claude-opus-5-5": (
        "Claude Opus 5.5",
        {lvl: f"claude-opus-5-5-{lvl}" for lvl in ("low", "medium", "high")},
    ),
}
_ORDER = ["low", "medium", "high", "xhigh", "max"]
_GROK_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


class BackendUnavailable(RuntimeError):
    """A backend cannot answer right now — quota spent, at capacity, login gone, unreachable —
    and the next one in the fallback chain should. Mistakes of the Bot's own (bad requests,
    broken configuration) must not be of this kind: falling back would hide them."""


class ThreadLost(RuntimeError):
    """The thread to resume is not there any more, or cannot be gone on with. The backend itself
    may be well: the caller asks again in a new thread, with the conversation as text."""


@dataclass(frozen=True, slots=True)
class ModelChoice:
    value: str  # "<backend>:<family>", what the slash command stores
    label: str
    backend: str
    family: str


@dataclass(frozen=True, slots=True)
class Resolved:
    backend: str
    model: str  # exact slug / model name to run
    effort: str  # effort actually applied ("" = the model has none)


def choices(codex_model: str) -> list[ModelChoice]:
    from . import grok  # late: grok imports codex, which imports this module

    out = [ModelChoice(f"{CODEX}:{codex_model}", f"Codex · {codex_model}", CODEX, codex_model)]
    out += [grok_choice(m.id, m.name) for m in grok.cached_models()]
    out += [
        ModelChoice(f"{AGY}:{fam}", label, AGY, fam) for fam, (label, _) in AGY_FAMILIES.items()
    ]
    return out


def grok_choice(model_id: str, name: str = "") -> ModelChoice:
    return ModelChoice(f"{GROK}:{model_id}", f"Grok · {name or model_id}", GROK, model_id)


def router_choice(backend: str, model_id: str, name: str = "") -> ModelChoice:
    """A router model as a choice: the free tier changes weekly, so any id is a valid value."""
    label = f"{ROUTER_LABELS[backend]} · {name or model_id}"
    return ModelChoice(f"{backend}:{model_id}", label, backend, model_id)


def openrouter_choice(model_id: str, name: str = "") -> ModelChoice:
    return router_choice(OPENROUTER, model_id, name)


# Stored values name the family they were saved under: member and thread settings, routes in
# conversation state, MODEL_CHAIN / CODEX_FALLBACK_MODEL. A replaced family is read as its
# successor here, so those values keep working without a data migration.
RENAMED = {
    f"{AGY}:gemini-3.8-flash": f"{AGY}:gemini-helium",
    f"{AGY}:gemini-4-argon": f"{AGY}:gemini-4-neon",
}


def current(value: str) -> str:
    """`value` ("<backend>:<family>|<effort>" or a slug) with a family in RENAMED, or one of its
    slugs ("agy:gemini-3.8-flash-high"), replaced by its successor; anything else unchanged."""
    for old, new in RENAMED.items():
        if value == old or value.startswith((f"{old}-", f"{old}|")):
            return new + value[len(old) :]
    return value


def split_stored(value: str) -> tuple[str, str]:
    """Stored per-member value "<backend>:<family>|<effort>" -> (choice value, effort or ""),
    a replaced family read as its successor (`current`)."""
    choice, _, effort = current(value).partition("|")
    return choice, effort.strip()


def parse_choice(value: str, codex_model: str, default: str = "") -> ModelChoice:
    """Resolve a stored value; empty, unknown or stale values fall back to `default` (the
    DEFAULT_MODEL setting, itself a stored value) and then to Codex. Values stored by the
    earlier slug-based command ("agy:gemini-4-hydrogen-high") still map."""
    value = split_stored(value)[0]
    if not value and default:
        return parse_choice(default, codex_model)
    for choice in choices(codex_model):
        if choice.value == value:
            return choice
    if value.startswith(f"{GROK}:") and _GROK_ID.fullmatch(value.split(":", 1)[1]):
        # Any well-formed id: the catalog may not be loaded yet; the sidecar is the judge.
        return grok_choice(value.split(":", 1)[1])
    for backend in ROUTER_BACKENDS:
        if value.startswith(f"{backend}:") and len(value) > len(backend) + 1:
            return router_choice(backend, value.split(":", 1)[1])
    if value.startswith(f"{AGY}:"):
        slug = value.split(":", 1)[1]
        for fam, (_, by_effort) in AGY_FAMILIES.items():
            if slug in by_effort.values():
                return parse_choice(f"{AGY}:{fam}", codex_model)
    if default and split_stored(default)[0] != value:
        return parse_choice(default, codex_model)
    return choices(codex_model)[0]


async def run_batch(
    prompt: str,
    config,
    *,
    schema=None,
    effort: str = "",
    isolated: bool = False,
    images: Sequence[Path] = (),
    spare: str | Sequence[str] = "",
    web_search: bool = False,
) -> str:
    """One background turn (memory consolidation, social classification, emoji descriptions)
    as text; `images` go along with it. `spare` names the agy model, or the agy models in order,
    that take over while Codex is unavailable, in place of CODEX_FALLBACK_MODEL; each one whose
    pool is under its reserve or that fails is skipped for the next. `web_search` keeps Codex's
    own web search on in an isolated turn (agy's search is never denied).

    Batch jobs have nobody watching to retry them, so a spent subscription or temporarily full
    model must not simply fail: the same CODEX_FALLBACK_MODEL that answers members takes over.
    agy keeps its own deny-list
    (commands, writes, URL reads and MCP are all refused) and is given a fresh conversation each
    time, which is what `isolated` buys on the Codex side.
    """
    from .codex import CodexFallbackError, run_codex

    try:
        result = await run_codex(
            prompt,
            config,
            effort=effort,
            raw=True,
            schema=schema,
            isolated=isolated,
            images=images,
            web_search=web_search,
        )
        return result.text
    except CodexFallbackError as unavailable:
        if isinstance(spare, str):
            target = (
                Resolved(AGY, spare, "")
                if spare
                else fallback_target(
                    config.codex_fallback_model, config.codex_model, config.codex_reasoning_effort
                )
            )
            if target is None or target.backend != AGY:
                raise
            models = [target.model]
        else:
            models = list(spare)
        if not models:
            raise
        LOGGER.warning(
            "Codex unavailable (%s: %s); running this batch on %s",
            type(unavailable).__name__,
            unavailable,
            " then ".join(models),
        )
        last = len(models) - 1
        for index, model in enumerate(models):
            try:
                return await _agy_batch(prompt, config, model, schema, images)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # the next spare, if any, stands in
                if index == last:
                    raise
                LOGGER.warning(
                    "agy batch on %s failed (%s); next %s", model, error, models[index + 1]
                )
        raise unavailable  # not reached: the last model raises above


async def _agy_batch(prompt: str, config, model: str, schema, images: Sequence[Path]) -> str:
    """One batch turn on agy `model`; AgyUnavailable when its pool is under its reserve or spent."""
    from . import agy as agy_module
    from .agy import run_agy

    agy_module.check_pool(model)  # under its reserve: the Codex failure stands

    async def attempt() -> str:
        try:
            result = await run_agy(
                prompt, config, model, raw=True, schema=schema, plain=True, images=images
            )
        except agy_module.AgyUnavailable as error:
            agy_module.note_spent(model, error)
            raise
        return result.text

    try:
        return await attempt()
    except agy_module.AgyNetworkError as dropped:
        # Nobody is there to ask again, and a dropped connection usually holds the next
        # time: once more, from the start. Resuming the broken conversation is not used —
        # whether a cut-off --json-schema run can be continued is unverified, and what it
        # had done so far was mostly web searches, cheap to redo.
        LOGGER.warning("agy batch connection dropped (%s); trying once more", dropped)
    try:
        text = await attempt()
    except agy_module.AgyUnavailable as error:
        LOGGER.warning("agy batch retry failed too: %s", error)
        raise
    LOGGER.info("agy batch retry succeeded")
    return text


def fallback_target(stored: str, codex_model: str, default_effort: str) -> Resolved | None:
    """The spare backend to answer on while Codex quota/capacity is unavailable, written like a
    member's stored model ("<backend>:<family>|<effort>"). Empty means no fallback; so does Codex
    itself, which cannot stand in for its own outage."""
    if not stored:
        return None
    choice = parse_choice(stored, codex_model)
    if choice.backend == CODEX:
        return None
    return resolve(choice, split_stored(stored)[1] or default_effort)


def _closest(effort: str, offered: list[str] | tuple[str, ...]) -> str:
    """The offered level closest at or below `effort`, else the lowest offered."""
    wanted = _ORDER.index(effort) if effort in _ORDER else len(_ORDER)
    for level in reversed(_ORDER[: wanted + 1]):
        if level in offered:
            return level
    return next((level for level in _ORDER if level in offered), offered[0] if offered else "")


def resolve(choice: ModelChoice, effort: str) -> Resolved:
    """Map the shared effort option onto what this backend/family can actually run."""
    if choice.backend == CODEX:
        return Resolved(CODEX, choice.family, effort)
    if choice.backend == GROK:
        from . import grok

        model = grok.cached_model(choice.family)
        if model is None:
            return Resolved(GROK, choice.family, effort)  # the sidecar validates it
        if not model.efforts:
            # No menu: the sidecar refuses any effort, with a 400 that does not fall back.
            return Resolved(GROK, choice.family, "")
        return Resolved(
            GROK,
            choice.family,
            effort if effort in model.efforts else _closest(effort, model.efforts),
        )
    if choice.backend in ROUTER_BACKENDS:
        return Resolved(choice.backend, choice.family, effort)  # applied only if the model takes it
    _label, by_effort = AGY_FAMILIES[choice.family]
    if effort in by_effort:
        return Resolved(AGY, by_effort[effort], effort)
    # requested level not offered: take the closest level at or below it, else the lowest
    wanted = _ORDER.index(effort) if effort in _ORDER else len(_ORDER)
    for level in reversed(_ORDER[: wanted + 1]):
        if level in by_effort:
            return Resolved(AGY, by_effort[level], level)
    lowest = next(level for level in _ORDER if level in by_effort)
    return Resolved(AGY, by_effort[lowest], lowest)


def fallback_chain(member: ModelChoice, chain: tuple[str, ...], codex_model: str,
                   default_effort: str, legacy_spare: str = "",
                   routed: bool = False) -> list[Resolved]:  # fmt: skip
    """Where a turn goes when the member's backend cannot answer: the MODEL_CHAIN entries after
    the member's backend, in order ("grok → codex → agy": a Grok turn may end on Codex, then
    agy; a Codex turn on agy; never back up the chain). A backend missing from the chain (the
    routers) has no fallback. Without MODEL_CHAIN, the old single CODEX_FALLBACK_MODEL spare
    still backs Codex.

    A `routed` turn went where the Bot sent it, not where the member asked, so it may sit
    anywhere in the chain (agy for creative writing, Codex for code): its spares are every
    other chain entry in chain order ("agy → grok → codex"), not only the ones after it."""
    if not chain:
        spare = fallback_target(legacy_spare, codex_model, default_effort)
        return [spare] if spare is not None and member.backend == CODEX else []
    entries = [
        (parse_choice(f"{CODEX}:{codex_model}" if entry == CODEX else entry, codex_model),
         split_stored(entry)[1] or default_effort)
        for entry in chain
    ]  # fmt: skip
    backends = [choice.backend for choice, _ in entries]
    if not routed and member.backend not in backends:
        return []  # a routed target outside the chain still falls back along all of it
    after = entries if routed else entries[backends.index(member.backend) + 1 :]
    return [resolve(choice, effort) for choice, effort in after if choice.backend != member.backend]

"""Compares rendered scenarios with the committed baselines, and writes new baselines only when
asked to by name (`python -m integration.visual update`).

The baselines are the spec. A check never writes to baselines/; a nonzero pixel diff, a size
change, a missing baseline or a different render environment all fail. When a change to the
Bot's output is intended, regenerate with `update` and let the PR show the new images for
review; never regenerate to make a failing check pass."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from integration.visual import png
from integration.visual.render import BASELINES, ENVIRONMENT, Renderer


@dataclass(frozen=True)
class Result:
    name: str
    changed: int  # differing pixels; -1 when there was no baseline to compare with
    detail: str

    @property
    def ok(self) -> bool:
        return self.changed == 0


def environment_problems(current: dict[str, Any]) -> list[str]:
    if not ENVIRONMENT.is_file():
        return [f"no {ENVIRONMENT.name} next to the baselines"]
    recorded = json.loads(ENVIRONMENT.read_text())
    problems = []
    for key in sorted(set(recorded) | set(current)):
        if recorded.get(key) != current.get(key):
            problems.append(f"{key}: baselines {recorded.get(key)!r}, here {current.get(key)!r}")
    return problems


async def check(
    scenarios: dict[str, list[dict[str, Any]]], renderer: Renderer, out: Path
) -> list[Result]:
    """Renders each scenario and compares it with its baseline (see `compare`)."""
    images = {name: await renderer.render(messages) for name, messages in scenarios.items()}
    return compare(scenarios, images, renderer.environment(), out)


def compare(
    scenarios: dict[str, list[dict[str, Any]]],
    images: dict[str, bytes],
    environment: dict[str, Any],
    out: Path,
) -> list[Result]:
    """Writes `<name>.actual.png` and `<name>.payload.json` for every scenario into `out`,
    `<name>.diff.png` for each that differs, and the render environment as `environment.json`
    (so a run's output can become reference baselines after review)."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "environment.json").write_text(json.dumps(environment, indent=2, sort_keys=True) + "\n")
    results = []
    for name, messages in scenarios.items():
        actual = images[name]
        (out / f"{name}.actual.png").write_bytes(actual)
        (out / f"{name}.payload.json").write_text(
            json.dumps(messages, ensure_ascii=False, indent=2)
        )
        baseline_path = BASELINES / f"{name}.png"
        if not baseline_path.is_file():
            results.append(Result(name, -1, "no baseline"))
            continue
        baseline = png.decode(baseline_path.read_bytes())
        found = png.diff(baseline, png.decode(actual))
        if found.changed:
            (out / f"{name}.diff.png").write_bytes(png.encode(found.image))
        detail = "identical" if not found.changed else f"{found.changed} pixels differ"
        if not found.size_matches:
            current = png.decode(actual)
            detail += (
                f" (size {baseline.width}x{baseline.height} -> {current.width}x{current.height})"
            )
        results.append(Result(name, found.changed, detail))
    return results


async def update(scenarios: dict[str, list[dict[str, Any]]], renderer: Renderer) -> list[Path]:
    images = {name: await renderer.render(messages) for name, messages in scenarios.items()}
    return write_baselines(images, renderer.environment())


def write_baselines(images: dict[str, bytes], environment: dict[str, Any]) -> list[Path]:
    BASELINES.mkdir(parents=True, exist_ok=True)
    written = []
    for name, image in images.items():
        path = BASELINES / f"{name}.png"
        path.write_bytes(image)
        written.append(path)
    for stale in sorted({path.stem for path in BASELINES.glob("*.png")} - set(images)):
        (BASELINES / f"{stale}.png").unlink()
    ENVIRONMENT.write_text(json.dumps(environment, indent=2, sort_keys=True) + "\n")
    return written


def report(results: list[Result], environment: list[str]) -> str:
    lines = [f"{'ok  ' if r.ok else 'FAIL'} {r.name}: {r.detail}" for r in results]
    if environment:
        lines.append("FAIL environment differs from the one the baselines were made in:")
        lines += [f"  {problem}" for problem in environment]
    return "\n".join(lines)

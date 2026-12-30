"""python -m integration.visual {doctor,check,update} [--out DIR]

doctor  is this machine able to render, and in the environment the baselines were made in?
check   render every scenario from the Bot's own send paths and diff it against its baseline;
        exits 1 on any difference (images go to --out)
update  rewrite baselines/ and environment.json; only for an intended change in the Bot's output,
        never to make a failing check pass"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

from integration.visual.check import check, environment_problems, report, update
from integration.visual.render import ENVIRONMENT, Renderer, RenderError
from integration.visual.scenarios import OfflineSink, drive, offline_client

DEFAULT_OUT = Path(tempfile.gettempdir()) / "dcb-visual"


async def _scenarios(state: Path) -> dict:
    client = offline_client(state)
    try:
        return await drive(client, OfflineSink())
    finally:
        await client.close()


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m integration.visual")
    parser.add_argument("command", choices=("doctor", "check", "update"))
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where check writes images")
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="dcb-visual-"))
    try:
        async with Renderer(scratch) as renderer:
            current = renderer.environment()
            problems = environment_problems(current)
            if args.command == "doctor":
                print(json.dumps(current, indent=2, sort_keys=True))
                print("matches baselines" if not problems else "\n".join(["DIFFERS:", *problems]))
                return 0 if not problems else 1
            scenarios = await _scenarios(scratch / "state")
            if args.command == "update":
                for path in await update(scenarios, renderer):
                    print(f"wrote {path}")
                print(f"wrote {ENVIRONMENT}")
                return 0
            results = await check(scenarios, renderer, args.out)
            print(report(results, problems))
            print(f"images: {args.out}")
            return 0 if all(result.ok for result in results) and not problems else 1
    except RenderError as error:
        print(f"cannot render: {error}", file=sys.stderr)
        return 2
    finally:
        shutil.rmtree(scratch, ignore_errors=True)  # fonts copy and state; never --out


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))

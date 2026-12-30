---
name: verify-discord-bot
description: Prove the Discord Codex Bot's user-facing behavior with evidence, without a member's Discord account. Drives the Bot's own send paths offline and diffs the drawn messages against pixel baselines (integration/visual), and runs the live checks against the Discord test server (integration/). Use after changing how answers, buttons or the thinking placeholder look or are sent, before calling such a change done, or when asked to verify, screenshot or visually check the Bot.
---

# Verify the Discord Codex Bot

The Bot's surface is Discord: members use slash commands and @mentions, and the Bot answers with
messages and buttons. An agent cannot play a member there. Discord does not let a bot run
another bot's slash commands, the Bot ignores messages from bots, and driving a user account
breaks Discord's terms. So verification has two surfaces, and neither is Discord's own client:

- **Offline (always available):** real Bot code (`send_answer`, `_run_tracked`) sends into a
  recorder. The recorded payloads are drawn with @skyra/discord-components-core 5.0.0 in headless
  Chromium and diffed pixel for pixel against `integration/visual/baselines/`.
- **Live (needs the test bot's secrets):** the Bot logs in to the test server, registers its
  commands, posts the same scenarios, reads them back from Discord's API and diffs the drawing
  of the read-back against the same baselines.

A zero diff proves the Bot's output did not change. It does not prove how Discord's client
draws it. Say so whenever you report a visual result.

## Rules that do not bend

- The baselines are the spec. Never run `update`, edit a baseline or `environment.json`, or
  change `integration/visual/render.py`, `markdown.py`, `png.py` or the scenarios to make a
  failing check pass. A nonzero diff is a failure: open `<name>.diff.png` and explain the
  changed pixels.
- If a baseline looks wrong, stop and ask the user. Do not fix it.
- Regenerate baselines only when the user's change is meant to alter the Bot's output, and only
  on the reference environment (below). The PR must show the new PNGs for review.

## Launch

From the repository root:

```bash
.claude/skills/verify-discord-bot/scripts/verify setup
```

It runs `uv sync --frozen`, `uv run playwright install chromium`, checks for the fonts, and runs
`npm ci --ignore-scripts` in `integration/visual`. The fonts come from the system:
`sudo apt-get install -y fonts-noto-cjk fonts-noto-color-emoji` (Ubuntu). Nothing stays running.
Every `verify` call starts and stops its own Chromium, and the live check starts and stops its
own Bot process. Ready means `verify doctor` exits 0.

Never run the live check against the production Bot's token. It needs a separate test bot and
logs in as it.

## Doctor

```bash
.claude/skills/verify-discord-bot/scripts/verify doctor
```

Read-only. It launches Chromium once and prints the render environment: Chromium and Playwright
versions, the installed component packages, the font files' SHA-256 and the page width. The last
line says whether it matches `integration/visual/baselines/environment.json`. Exit 1 means a
diff here would compare different environments. Report that as the result and do not read the
pixels. Exit 2 means it cannot render at all, for example missing fonts or `node_modules`.

The reference environment is GitHub's `ubuntu-24.04` runner in `.github/workflows/visual.yml`.
Another machine matches it only when doctor says so.

## Drive

- **Visual check, offline:** `verify visual [DIR]` runs `python -m integration.visual check`.
  It renders each scenario in `integration/visual/scenarios.py` (`NAMES`) and exits 1 on any
  differing pixel, missing baseline or environment change.
- **Live checks:** `verify live [DIR]` needs `DISCORD_TEST_BOT_TOKEN`, `DISCORD_TEST_GUILD_ID`
  and `DISCORD_TEST_CHANNEL_ID` in the environment. It runs `integration/test_discord_live.py`
  (login, guild command registration, a split answer read back) and
  `integration/test_visual_live.py` (the scenarios posted, read back and diffed). Without the
  secrets both skip. With `REQUIRE_DISCORD_LIVE=1`, which the script sets, a missing secret
  fails the run.
- **In CI, on demand:** add the `visual-check` label to a PR. Pushes rerun it while the label
  stays. Or use Actions > Visual check > Run workflow. Neither runs on unlabeled PRs, and
  neither is a required check.
- **Unit coverage of the harness:** `uv run pytest tests/test_visual_harness.py` covers the PNG
  codec, the markdown conversion and the offline scenarios, without a browser. The regular CI
  runs it.

To add a scenario, add it to `ANSWERS` (or a new driver in `drive`) using the Bot's own send
path, then generate its baseline on the reference environment.

## Evidence

Each check writes the following to its output directory: `<name>.actual.png`,
`<name>.payload.json` (the exact `content` and `components` drawn), `<name>.diff.png` for each
scenario that differs (changed pixels in red over a faded baseline), and `report.txt`. In CI
the same files are the `visual-out` and `visual-live-out` artifacts. A proof names the scenario,
the surface (offline or live) and the doctor result.

Proof standards:
- Drive the Bot's real send path. Do not write payloads by hand for a proof.
- For the live surface, the payload comes from Discord's API read-back
  (`client.http.get_message`), not from what was sent.
- A skipped live check is not a pass. Say it skipped and why.
- The render page aborts every request outside its own origin and fails on any blocked request,
  page error or console warning, so a CDN avatar or web font cannot slip in.

## Cleanup

`verify clean` removes `integration/visual/node_modules`. Evidence directories under
`/tmp/dcb-verify/` and `/tmp/dcb-visual*` are never removed by it. The check deletes its own
font copy and scratch state. The live test deletes every message it posted, pass or fail, and
closes its Bot client. Kill only processes you started yourself, never by name.

## Helpers

- `scripts/verify {setup,doctor,visual,live,clean}`: the commands above.
- `python -m integration.visual {doctor,check,update} [--out DIR]`: the engine. Run `update`
  only under the rules above.
- Reference baselines come from the runner, not from your machine. On a PR whose change is
  meant to alter the Bot's messages, add the `visual-update` label. The workflow renders on
  `ubuntu-24.04`, commits `integration/visual/baselines/` to the PR branch, and takes the label
  off. Look at every changed PNG in the PR diff, then expect a zero diff from the next
  `visual-check` run. GitHub holds the runs that the workflow's own commit starts until someone
  presses "Approve and run" on the PR; the next push, or re-adding `visual-check`, runs the
  check instead. On a branch without a PR, run the Visual
  check workflow by hand with "update baselines" ticked and commit the `visual-baselines`
  artifact after review.

## Feature map

`features/README.md` indexes the user-facing features this skill can drive. Keep it current
with `/pstack:maintain-verification-skill` as features change.

# Discord Codex Bot verification map

The maintained source for verifying what members see from the Bot. Read this index, then use
the matching feature file as the recipe.

## Baseline preconditions

- Run `scripts/verify setup` once per checkout, then `scripts/verify doctor`. It must exit 0
  before you read pixel results.
- Offline runs need nothing else: the scenarios build a client from `integration.live.bot_env`
  with a dummy token and never connect.
- Live runs need a separate test bot (Message Content Intent on; invited with `bot` and
  `applications.commands`; View Channel, Send Messages, Read Message History) and the three
  `DISCORD_TEST_*` settings. Never use the production token.
- Never drive the production Bot or a channel members use.

## Driving conventions

- Every journey goes through the Bot's own send paths (`send_answer`, `_run_tracked`), never a
  hand-written payload.
- Scenario names in `integration/visual/scenarios.py` (`NAMES`) are the stable handles. A
  baseline is `integration/visual/baselines/<name>.png`.
- Commands are literal. Run them from the repository root.

## Proof and skip reporting

- Report each scenario's result line (`ok` or `FAIL ... pixels differ`) and the doctor result.
- Attach `<name>.actual.png`, and `<name>.diff.png` for each failure.
- A live skip, for missing secrets or a missing gate, is reported as skipped, never as passed
  through the offline path.
- Say once that the drawing is @skyra/discord-components-core, not Discord's client.

## Feature entry contract

Each feature file starts with an H1 and one paragraph on the member-visible behavior, then four
H2s in this order: `Sub-features`, `How to get to it (user POV)`, `Driving it with integration/visual`,
`Gotchas`.

## Features

- [Answers](./answers.md): the quoted question, the answer, the split into messages, and the 🔁/👍 buttons.
- [Thinking placeholder](./placeholder.md): 🤔 while working, the streamed tail, and ❌ cancel.
- [Startup](./startup.md): login and slash command registration in the test server (live only).

Not mapped yet, candidates for `/pstack:maintain-verification-skill`: `/codex-help` output,
embedfix preview links, linkclean, reminders, `/codex-wish`, `/codex-image`, card scan.

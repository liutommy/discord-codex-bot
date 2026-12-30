# Thinking placeholder

While an answer is being written, the Bot shows 🤔 思考中… with a ❌ 取消 button. As text
streams in, it repaints the placeholder with the latest tail and a " ▌" cursor. When the member
presses ❌ (or runs `/codex-stop`), the placeholder becomes ⛔ 已取消。 with no buttons.

## Sub-features

- `placeholder-thinking`: 🤔 思考中… with the ❌ 取消 button.
- `placeholder-streaming`: the streamed partial answer ending in " ▌", button kept.
- `placeholder-cancelled`: ⛔ 已取消。 with no components.

## How to get to it (user POV)

- Any `/codex` or @mention question shows the placeholder until the answer replaces it.
- ❌ on the placeholder, or `/codex-stop`, cancels it.

## Driving it with integration/visual

Preconditions: `scripts/verify doctor` exits 0.

- **Draw and diff the three states:** `scripts/verify visual /tmp/dcb-verify/placeholder`. Expect
  `ok placeholder-*`. The driver runs `_run_tracked`, streams one delta, then cancels the task
  as ❌ does.
- **Live:** `scripts/verify live`. The placeholder is sent once, then edited for each state, and
  read back after every edit.

## Gotchas

- Streaming repaints are throttled to one per 1.5 s (`STREAM_EDIT_SECONDS`). The driver sends
  one delta, so it is never throttled. A driver that sends more must expect fewer states.
- The cancel journey cancels the task directly. The button's own owner check (`NOT_YOURS`) is
  covered by tests/test_bot.py, not here.
- The 🎬 long-video interim (`VIDEO_INTERIM`) is not drawn yet.

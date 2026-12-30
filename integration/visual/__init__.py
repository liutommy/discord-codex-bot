"""The on-demand visual check of the Bot's messages (.github/workflows/visual.yml).

Draws the messages the Bot's own send paths produce with @skyra/discord-components-core in
headless Chromium and diffs them pixel for pixel against baselines/. It proves the Bot's output
did not change; it does not show how Discord's own client draws it. See
.claude/skills/verify-discord-bot/SKILL.md for how to run it and when to update baselines."""

# Startup

When the Bot starts, it logs in, copies its slash commands to each allowed guild and syncs them,
so members see `/codex`, `/codex-help` and the rest in the command picker. Only a real Discord
server can show this.

## Sub-features

- `login`: the client reaches ready with the test bot's token within 90 s.
- `commands`: the guild's registered commands equal the Bot's own command tree.
- `post-readback`: a split answer posted in the test channel reads back unchanged, under the
  limit, pinging no one.

## How to get to it (user POV)

- Start the Bot. In the allowed server, typing `/codex` lists the Bot's commands.

## Driving it with integration/visual

Preconditions: the three `DISCORD_TEST_*` settings, and a test bot invited to the test guild.

- **Run it:** `scripts/verify live /tmp/dcb-verify/startup`. Expect
  `integration/test_discord_live.py .` in the report.
- **In CI:** `.github/workflows/integration.yml` runs it on ready-for-review PRs that change the
  Bot's code.

## Gotchas

- Without the secrets the test skips. That is not a pass.
- The Codex login check is stubbed as valid (the runner has no Codex CLI), and operator DMs are
  stubbed out. A login-alert regression is not covered here.
- A sync failure is only logged by the Bot. The test compares registered commands to catch it.

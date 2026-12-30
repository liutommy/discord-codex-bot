# Answers

A member asks with `/codex prompt:...` or an @mention, and the Bot answers in the channel. The
answer opens with **問** and the question quoted in a block quote, cut at 300 characters with
"…". A resumed thread adds （續接）. The answer follows in Discord markdown. An answer over 2000
characters is split into several messages at line breaks. The first message carries two buttons,
🔁 重答 and 👍 記住. The rest carry none.

## Sub-features

- `answer-short`: a one-line answer under a quoted question.
- `answer-markdown`: headers, numbered and bullet lists, a code block, inline code, a link,
  bold, italic, underline, strikethrough, spoiler, quote and subtext.
- `answer-long-split`: a 60-line answer split into several messages, with buttons on the first only.
- `answer-resumed-long-prompt`: a question over 300 characters cut with "…", tagged （續接）.

## How to get to it (user POV)

- `/codex prompt:<question>` in an allowed channel.
- `@Bot <question>` in an allowed channel. It is a reply to the member, with the same body.
- 🔁 on an earlier answer posts a new answer as a follow-up. This is the path the scenarios drive
  (`send_answer`).

## Driving it with integration/visual

Preconditions: `scripts/verify doctor` exits 0.

- **Draw and diff all answers:** `scripts/verify visual /tmp/dcb-verify/answers`. Expect
  `ok answer-*` lines and exit 0.
- **Inspect one:** open `/tmp/dcb-verify/answers/answer-long-split.actual.png`. Its
  `.payload.json` shows each message's `content` (each ≤ 2000 characters) and `components`
  (first message only).
- **Live round trip:** `scripts/verify live /tmp/dcb-verify/answers-live` with the secrets set.
  Expect `ok answer-*`. The messages are posted, read back and deleted.

## Gotchas

- In the test guild, a custom emoji named like `REMEMBER_EMOJI_NAME` replaces 👍 on the live
  surface. The live drawing then shows `:name:` and differs from the baseline. That is a setup
  difference, not a regression.
- The @mention path (`message.reply`) and the slash path (`interaction.followup`) are not driven
  separately. Both use the same `format_reply` / `split_discord_message` / `AnswerView`.
- The markdown conversion approximates Discord's parser. Nested lists draw flat.

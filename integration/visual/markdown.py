"""The subset of Discord markdown the Bot's answers use, turned into @skyra/discord-components
elements. Every piece of message text is HTML-escaped: the content is member and model text,
and it must never become markup on the render page.

This approximates Discord's own parser (nested lists render flat, for one); it only has to turn
the same content into the same picture every time, so the visual check sees a change in what
the Bot posted. It does not claim to show how Discord's client draws it."""

from __future__ import annotations

import re
from html import escape

FENCE = "```"
HEADER = re.compile(r"(#{1,3}) (.+)")
SUBTEXT = re.compile(r"-# (.+)")
BULLET = re.compile(r"\s*[-*] (.+)")
NUMBERED = re.compile(r"\s*(\d{1,9})\. (.+)")

# Earliest match wins; ties go to the pattern listed first.
INLINE = [
    ("escape", re.compile(r"\\([\\*_~`|<>\[\]()#\-.])")),
    ("code", re.compile(r"``(.+?)``|`([^`]+)`")),
    ("custom_emoji", re.compile(r"<a?:(\w{2,32}):\d{15,21}>")),
    ("mention", re.compile(r"<(@!?|@&|#)(\d{15,21})>")),
    ("masked", re.compile(r"\[([^\]\n]+)\]\(<?(https?://[^)\s>]+)>?\)")),
    ("autolink", re.compile(r"<(https?://[^>\s]+)>")),
    # ASCII only: a URL ends at CJK text or full-width punctuation right after it.
    ("url", re.compile(r"https?://[^\s<>\x80-\U0010ffff]*[^\s<>.,:;\"')\]!?\x80-\U0010ffff]")),
    ("bold", re.compile(r"\*\*(.+?)\*\*", re.S)),
    ("underline", re.compile(r"__(.+?)__", re.S)),
    ("italic", re.compile(r"\*(?![\s*])(.+?)(?<![\s*])\*|\b_(?!_)(.+?)(?<!_)_\b", re.S)),
    ("strike", re.compile(r"~~(.+?)~~", re.S)),
    ("spoiler", re.compile(r"\|\|(.+?)\|\|", re.S)),
]
WRAP = {
    "bold": "discord-bold",
    "underline": "discord-underlined",
    "italic": "discord-italic",
    "strike": "s",
    "spoiler": "discord-spoiler",
}
MENTION_TYPE = {"@": "user", "@!": "user", "@&": "role", "#": "channel"}


def inline(text: str) -> str:
    out: list[str] = []
    at = 0
    while at < len(text):
        best = None
        for name, pattern in INLINE:
            found = pattern.search(text, at)
            if found and (best is None or found.start() < best[1].start()):
                best = (name, found)
        if best is None:
            break
        name, found = best
        out.append(escape(text[at : found.start()]))
        out.append(_token(name, found))
        at = found.end()
    out.append(escape(text[at:]))
    return "".join(out)


def _token(name: str, found: re.Match[str]) -> str:
    if name == "escape":
        return escape(found[1])
    if name == "code":
        return f"<discord-code>{escape(found[1] or found[2])}</discord-code>"
    if name == "custom_emoji":
        # Its picture lives on Discord's CDN, which the render page never loads.
        return f'<span class="custom-emoji">:{escape(found[1])}:</span>'
    if name == "mention":
        kind = MENTION_TYPE[found[1]]
        return f'<discord-mention type="{kind}">{escape(found[2])}</discord-mention>'
    if name == "masked":
        return f'<discord-link href="{escape(found[2])}">{inline(found[1])}</discord-link>'
    if name in ("autolink", "url"):
        url = found[1] if name == "autolink" else found[0]
        return f'<discord-link href="{escape(url)}">{escape(url)}</discord-link>'
    inner = next(group for group in found.groups() if group is not None)
    tag = WRAP[name]
    return f"<{tag}>{inline(inner)}</{tag}>"


def blocks(content: str) -> str:
    lines = content.split("\n")
    out: list[str] = []
    run: list[str] = []  # plain lines waiting to be joined with <br>

    def flush() -> None:
        if run:
            text = "<br>".join(inline(line) for line in run)
            # Only blank lines between two blocks: keep the gap they leave.
            out.append(text or "<br>" * len(run))
            run.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith(FENCE):
            flush()
            code, i = _fence(lines, i)
            out.append(f"<discord-code multiline>{escape(code)}</discord-code>")
            continue
        if line.startswith(">>> "):
            flush()
            rest = "\n".join([line[4:], *lines[i + 1 :]])
            out.append(f"<discord-quote>{blocks(rest)}</discord-quote>")
            break
        if line.startswith("> ") or line == ">":
            flush()
            quoted = []
            while i < len(lines) and (lines[i].startswith("> ") or lines[i] == ">"):
                quoted.append(lines[i][2:])
                i += 1
            out.append(f"<discord-quote>{blocks(chr(10).join(quoted))}</discord-quote>")
            continue
        if header := HEADER.fullmatch(line):
            flush()
            level = len(header[1])
            out.append(f'<discord-header level="{level}">{inline(header[2])}</discord-header>')
        elif subtext := SUBTEXT.fullmatch(line):
            flush()
            out.append(f"<discord-subscript>{inline(subtext[1])}</discord-subscript>")
        elif BULLET.fullmatch(line):
            flush()
            items = []
            while i < len(lines) and (item := BULLET.fullmatch(lines[i])):
                items.append(f"<discord-list-item>{inline(item[1])}</discord-list-item>")
                i += 1
            out.append(f"<discord-unordered-list>{''.join(items)}</discord-unordered-list>")
            continue
        elif numbered := NUMBERED.fullmatch(line):
            flush()
            start = int(numbered[1])
            items = []
            while i < len(lines) and (item := NUMBERED.fullmatch(lines[i])):
                items.append(f"<discord-list-item>{inline(item[2])}</discord-list-item>")
                i += 1
            out.append(
                f'<discord-ordered-list start="{start}">{"".join(items)}</discord-ordered-list>'
            )
            continue
        else:
            run.append(line)
        i += 1
    flush()
    return "".join(out)


def _fence(lines: list[str], i: int) -> tuple[str, int]:
    """The code inside a fence opening at line i, and the index after its closing line. An
    unclosed fence runs to the end of the message, as in Discord."""
    first = lines[i][len(FENCE) :]
    if first.endswith(FENCE) and len(first) >= len(FENCE):
        return first[: -len(FENCE)], i + 1
    body: list[str] = []
    # A language tag is one word with nothing after it; anything else is code.
    if first and not re.fullmatch(r"[\w+#.-]+", first):
        body.append(first)
    i += 1
    while i < len(lines):
        if lines[i].rstrip().endswith(FENCE):
            tail = lines[i].rstrip()[: -len(FENCE)]
            if tail:
                body.append(tail)
            return "\n".join(body), i + 1
        body.append(lines[i])
        i += 1
    return "\n".join(body), i

"""The pieces of the visual check (integration/visual) that need no browser: the PNG codec and
diff, the markdown conversion, the page markup and the offline scenarios. The check itself runs
on demand in .github/workflows/visual.yml."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from discord_codex_bot.output import DISCORD_MESSAGE_LIMIT
from discord_codex_bot.ui import CANCELLED
from integration.visual import png
from integration.visual.markdown import blocks, inline
from integration.visual.render import _entry, message_html, page_html
from integration.visual.scenarios import NAMES, PLACEHOLDERS, OfflineSink, drive, offline_client


def _image(width: int, height: int, colour=(10, 20, 30, 255)) -> png.Image:
    return png.Image(width, height, bytes(colour) * width * height)


def _rgb_png(width: int, height: int, rows: list[bytes], filters: list[int]) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + body))
        return struct.pack(">I", len(body)) + kind + body + crc

    raw = b"".join(bytes([f]) + row for f, row in zip(filters, rows, strict=True))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return png.SIGNATURE + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(
        b"IEND", b""
    )


def test_png_round_trip() -> None:
    image = png.Image(2, 2, bytes(range(16)))
    assert png.decode(png.encode(image)) == image


def test_png_decodes_rgb_with_every_filter() -> None:
    # Two RGB pixels per row; each row stored with a different filter (all deltas of 1 or 0).
    pixel_rows = [bytes([1, 2, 3, 4, 5, 6])] * 5
    stored = [
        pixel_rows[0],  # None
        bytes([1, 2, 3, 3, 3, 3]),  # Sub: x - left
        bytes([0, 0, 0, 0, 0, 0]),  # Up: same as above
        bytes([1, 1, 2, 2, 2, 2]),  # Average: x - (left + up) // 2
        bytes([0, 0, 0, 0, 0, 0]),  # Paeth: predictor picks up
    ]
    decoded = png.decode(_rgb_png(2, 5, stored, [0, 1, 2, 3, 4]))
    expected = bytes([1, 2, 3, 255, 4, 5, 6, 255]) * 5
    assert decoded.rgba == expected


def test_png_rejects_what_it_cannot_read() -> None:
    with pytest.raises(ValueError, match="not a PNG"):
        png.decode(b"GIF89a")
    data = bytearray(png.encode(_image(1, 1)))
    data[20] ^= 0xFF  # inside IHDR: the CRC no longer matches
    with pytest.raises(ValueError, match="corrupt"):
        png.decode(bytes(data))


def test_diff_counts_every_changed_pixel_with_no_tolerance() -> None:
    base = _image(3, 2)
    assert png.diff(base, base).changed == 0
    one_off = bytearray(base.rgba)
    one_off[0] += 1  # one channel of one pixel, by one step
    found = png.diff(base, png.Image(3, 2, bytes(one_off)))
    assert found.changed == 1 and found.size_matches
    assert found.image.rgba[:4] == bytes(png.CHANGED)


def test_diff_of_different_sizes_fails_on_the_difference() -> None:
    found = png.diff(_image(3, 2), _image(3, 3))
    assert not found.size_matches and found.changed == 3
    assert (found.image.width, found.image.height) == (3, 3)


def test_markdown_escapes_member_text() -> None:
    html = blocks('<img src=x onerror="alert(1)"> **<script>**')
    assert "<img" not in html and "<script>" not in html
    assert "&lt;img" in html and "<discord-bold>&lt;script&gt;</discord-bold>" in html
    link = inline('[x](https://a.test/"onmouseover=1)')
    assert '"onmouseover' not in link


def test_markdown_blocks() -> None:
    html = blocks("**問**：\n> 第一行\n> 第二行\n\n## 標題\n- a\n- b\n```py\nx < 1\n```\n-# 小字")
    assert html == (
        "<discord-bold>問</discord-bold>："
        "<discord-quote>第一行<br>第二行</discord-quote>"
        "<br>"
        '<discord-header level="2">標題</discord-header>'
        "<discord-unordered-list><discord-list-item>a</discord-list-item>"
        "<discord-list-item>b</discord-list-item></discord-unordered-list>"
        "<discord-code multiline>x &lt; 1</discord-code>"
        "<discord-subscript>小字</discord-subscript>"
    )


def test_markdown_inline() -> None:
    assert inline("`**不是粗體**`") == "<discord-code>**不是粗體**</discord-code>"
    assert inline(r"\*字面\*") == "*字面*"
    assert inline("||雷|| ~~刪~~ __底__ *斜*") == (
        "<discord-spoiler>雷</discord-spoiler> <s>刪</s> "
        "<discord-underlined>底</discord-underlined> <discord-italic>斜</discord-italic>"
    )
    assert inline("見 https://a.test/p。") == (
        '見 <discord-link href="https://a.test/p">https://a.test/p</discord-link>。'
    )
    assert inline("<@123456789012345678>") == (
        '<discord-mention type="user">123456789012345678</discord-mention>'
    )
    # A custom emoji's picture is on Discord's CDN, which the page never loads.
    assert inline("<:ok:123456789012345678>") == '<span class="custom-emoji">:ok:</span>'


def test_unclosed_fence_runs_to_the_end() -> None:
    assert blocks("```\na\nb") == "<discord-code multiline>a\nb</discord-code>"


def test_message_html_draws_buttons_from_api_components() -> None:
    html = message_html(
        {
            "content": "hi",
            "components": [
                {
                    "type": 1,
                    "components": [
                        {"type": 2, "style": 2, "label": "重答", "emoji": {"name": "🔁"}},
                        {"type": 2, "style": 4, "label": "x", "disabled": True},
                    ],
                }
            ],
        }
    )
    assert '<discord-button type="secondary"><span class="emoji-glyph">🔁</span>重答' in html
    assert '<discord-button type="destructive" disabled>x' in html


def test_page_loads_nothing_but_its_own_origin() -> None:
    html = page_html([{"content": "https://cdn.discordapp.com/x.png", "components": []}])
    assert "<img" not in html
    assert 'avatar="data:image/svg+xml,' in html


def test_entry_resolves_package_exports() -> None:
    assert _entry("./index.js") == "./index.js"
    assert _entry({".": {"types": "./a.d.ts", "default": "./index.js"}}) == "./index.js"
    assert _entry({".": {"development": "./dev.js", "default": "./prod.js"}}) == "./prod.js"
    assert _entry(None) is None


async def test_offline_scenarios_come_from_the_bots_send_paths(tmp_path: Path) -> None:
    client = offline_client(tmp_path)
    try:
        scenarios = await drive(client, OfflineSink())
    finally:
        await client.close()
    assert tuple(scenarios) == NAMES
    for name, messages in scenarios.items():
        assert messages, name
        for message in messages:
            assert len(message["content"]) <= DISCORD_MESSAGE_LIMIT
    long = scenarios["answer-long-split"]
    assert len(long) > 1
    # Buttons ride on the first chunk only: 🔁 and 👍.
    labels = [item["label"] for item in long[0]["components"][0]["components"]]
    assert labels == ["重答", "記住"]
    assert all(not message["components"] for message in long[1:])
    assert scenarios["answer-short"][0]["content"].startswith("**問**：\n> 今天台北天氣如何？")
    assert "（續接）" in scenarios["answer-resumed-long-prompt"][0]["content"]
    thinking, streaming, cancelled = (scenarios[name][0] for name in PLACEHOLDERS)
    assert thinking["components"] and streaming["content"].endswith(" ▌")
    assert cancelled == {"content": CANCELLED, "components": []}

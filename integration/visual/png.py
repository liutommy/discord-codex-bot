"""PNG decode, encode and pixel diff on the standard library alone, so the visual check adds no
image dependency. Decodes the 8-bit, non-interlaced RGB and RGBA files Chromium writes; anything
else is refused rather than guessed at."""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

SIGNATURE = b"\x89PNG\r\n\x1a\n"
# What the diff image paints: a changed pixel red, an unchanged one a faded copy of the baseline.
CHANGED = (255, 0, 0, 255)


@dataclass(frozen=True)
class Image:
    width: int
    height: int
    rgba: bytes  # width * height * 4 bytes, row by row


def _chunks(data: bytes):
    if not data.startswith(SIGNATURE):
        raise ValueError("not a PNG file")
    at = len(SIGNATURE)
    while at < len(data):
        (length,) = struct.unpack(">I", data[at : at + 4])
        kind = data[at + 4 : at + 8]
        body = data[at + 8 : at + 8 + length]
        (crc,) = struct.unpack(">I", data[at + 8 + length : at + 12 + length])
        if zlib.crc32(kind + body) != crc:
            raise ValueError(f"corrupt PNG chunk {kind!r}")
        yield kind, body
        at += 12 + length


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def decode(data: bytes) -> Image:
    header = None
    compressed = bytearray()
    for kind, body in _chunks(data):
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            compressed += body
        elif kind == b"IEND":
            break
    if header is None:
        raise ValueError("PNG without IHDR")
    width, height, depth, color, _compression, _filter, interlace = header
    channels = {2: 3, 6: 4}.get(color)
    if depth != 8 or channels is None or interlace != 0:
        raise ValueError(f"unsupported PNG (depth {depth}, color {color}, interlace {interlace})")
    raw = zlib.decompress(bytes(compressed))
    stride = width * channels
    if len(raw) != height * (stride + 1):
        raise ValueError("PNG data does not match its size")
    out = bytearray(width * height * 4)
    previous = bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind = raw[start]
        line = bytearray(raw[start + 1 : start + 1 + stride])
        for x in range(stride):
            left = line[x - channels] if x >= channels else 0
            up = previous[x]
            corner = previous[x - channels] if x >= channels else 0
            if kind == 1:
                line[x] = (line[x] + left) & 0xFF
            elif kind == 2:
                line[x] = (line[x] + up) & 0xFF
            elif kind == 3:
                line[x] = (line[x] + ((left + up) >> 1)) & 0xFF
            elif kind == 4:
                line[x] = (line[x] + _paeth(left, up, corner)) & 0xFF
            elif kind != 0:
                raise ValueError(f"unknown PNG filter {kind}")
        if channels == 4:
            out[y * width * 4 : (y + 1) * width * 4] = line
        else:
            row = y * width * 4
            for x in range(width):
                out[row + x * 4 : row + x * 4 + 3] = line[x * 3 : x * 3 + 3]
                out[row + x * 4 + 3] = 255
        previous = line
    return Image(width, height, bytes(out))


def encode(image: Image) -> bytes:
    stride = image.width * 4
    raw = b"".join(
        b"\x00" + image.rgba[y * stride : (y + 1) * stride] for y in range(image.height)
    )

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + body))
        return struct.pack(">I", len(body)) + kind + body + crc

    header = struct.pack(">IIBBBBB", image.width, image.height, 8, 6, 0, 0, 0)
    return SIGNATURE + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(
        b"IEND", b""
    )


@dataclass(frozen=True)
class Diff:
    changed: int  # pixels that differ in any channel; any nonzero count is a failure
    size_matches: bool
    image: Image  # red where pixels differ, over a faded baseline


def diff(baseline: Image, actual: Image) -> Diff:
    """Exact comparison: no threshold, no anti-aliasing allowance. Images of different sizes
    differ everywhere outside their overlap."""
    size_matches = (baseline.width, baseline.height) == (actual.width, actual.height)
    if size_matches and baseline.rgba == actual.rgba:
        return Diff(0, True, baseline)
    width, height = max(baseline.width, actual.width), max(baseline.height, actual.height)
    out = bytearray(width * height * 4)
    changed = 0
    for y in range(height):
        for x in range(width):
            here = (y * width + x) * 4
            a = _pixel(baseline, x, y)
            b = _pixel(actual, x, y)
            if a is None or b is None or a != b:
                changed += 1
                out[here : here + 4] = bytes(CHANGED)
            else:
                out[here : here + 4] = bytes((*(255 - (255 - c) // 4 for c in a[:3]), 255))
    return Diff(changed, size_matches, Image(width, height, bytes(out)))


def _pixel(image: Image, x: int, y: int) -> bytes | None:
    if x >= image.width or y >= image.height:
        return None
    at = (y * image.width + x) * 4
    return image.rgba[at : at + 4]

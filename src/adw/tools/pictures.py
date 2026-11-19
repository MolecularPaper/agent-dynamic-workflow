"""Pictures for agents: what an image file shows, as text and as the picture itself.

An organization that builds something with a screen has to look at it, and its agents read text. In the third
test run the organization's test of its renderer was "the picture is not blank"; the renderer drew triangles
across the frame where a tile map belonged, the test passed, and so did every review, because nobody in the
organization could see the frame. ``view`` reads an image file and returns a description any model can read
(size, colours, a coarse map of where the colours are) with the picture attached for the providers that can
show it to their model.

Formats: PPM (P6, what a program writes in ten lines) and PNG are decoded here, described, and sent as PNG;
JPEG, GIF and WebP are passed on as they are, without a description. No imaging library is needed.

Limits: the Claude Agent SDK reads the messages of its CLI into a buffer of 1 MB and a tool result comes back
through it in base64, so a picture is attached with at most ``MAX_BYTES`` encoded; a larger one is reduced
(every n-th pixel) until it fits. Beyond ``MAX_SIDE`` pixels on a side the API reduces a picture itself.
"""

from __future__ import annotations

import struct
import zlib
from collections import Counter
from pathlib import Path

from adw.llm.base import Picture, ToolOutput

MAX_BYTES = 600_000
MAX_SIDE = 1568
MAX_PIXELS = 8192 * 8192
MAX_FILE = 64 * 1024 * 1024  # a file larger than this is not read at all
MAX_REDUCTION = 8
COLUMNS, ROWS = 32, 18
LETTERS = "abcdefghijkl"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# A Worker that was shown the broken frame reported "rendering verified: 6564 distinct colours".
JUDGE = ("Say what it shows (which shapes, where) and compare that with what was to be drawn: the number of colours "
         "says nothing about whether it is the right picture.")


class PictureError(ValueError):
    """The file is not a picture that can be read here; the message says why."""


def kind_of(data: bytes) -> str | None:
    """``ppm``, ``png`` or the media type of a format that is passed on as it is; None for anything else."""
    if data[:2] == b"P6" and data[2:3].isspace():
        return "ppm"
    if data[:8] == PNG_SIGNATURE:
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def read_ppm(data: bytes) -> tuple[int, int, bytes]:
    """Width, height and RGB bytes of a binary PPM (P6, 8 bits a channel; comments are allowed in the header)."""
    fields: list[bytes] = []
    pos = 0
    while len(fields) < 4:
        while pos < len(data) and data[pos:pos + 1].isspace():
            pos += 1
        if data[pos:pos + 1] == b"#":
            end = data.find(b"\n", pos)
            pos = len(data) if end < 0 else end + 1
            continue
        start = pos
        while pos < len(data) and not data[pos:pos + 1].isspace():
            pos += 1
        if start == pos:
            raise PictureError("the PPM header is cut short")
        fields.append(data[start:pos])
    pos += 1  # the one whitespace byte between the header and the pixels
    try:
        width, height, top = int(fields[1]), int(fields[2]), int(fields[3])
    except ValueError:
        raise PictureError("the PPM header does not hold a width, a height and a maximum value") from None
    if fields[0] != b"P6" or top != 255:
        raise PictureError(f"only binary PPM with 8 bits a channel is read (P6 with maximum 255), not {fields[0].decode('ascii', 'replace')} with {top}")
    size = width * height * 3
    if width <= 0 or height <= 0 or width * height > MAX_PIXELS or len(data) - pos < size:
        raise PictureError(f"the PPM says {width}x{height} pixels and holds {max(len(data) - pos, 0)} of the {max(size, 0)} bytes that needs")
    return width, height, data[pos:pos + size]


def _unfilter(kind: int, line: bytes, prior: bytes, step: int) -> bytes:
    if kind == 0:
        return line
    if kind == 2:
        return bytes((a + b) & 255 for a, b in zip(line, prior, strict=True))
    out = bytearray(line)
    if kind == 1:
        for i in range(step, len(out)):
            out[i] = (out[i] + out[i - step]) & 255
    elif kind == 3:
        for i in range(len(out)):
            out[i] = (out[i] + (((out[i - step] if i >= step else 0) + prior[i]) >> 1)) & 255
    elif kind == 4:
        for i in range(len(out)):
            a, b, c = (out[i - step], prior[i], prior[i - step]) if i >= step else (0, prior[i], 0)
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            out[i] = (out[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
    else:
        raise PictureError(f"the PNG uses a row filter that does not exist ({kind})")
    return bytes(out)


def _interleave(red: bytes, green: bytes, blue: bytes) -> bytes:
    out = bytearray(len(red) * 3)
    out[0::3], out[1::3], out[2::3] = red, green, blue
    return bytes(out)


def read_png(data: bytes) -> tuple[int, int, bytes]:
    """Width, height and RGB bytes of a PNG with 8 bits a channel that is not interlaced (what programs and
    screenshot tools write). Transparency is dropped."""
    if data[:8] != PNG_SIGNATURE:
        raise PictureError("not a PNG")
    pos, header, palette, packed = 8, None, b"", []
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR" and len(body) == 13:
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = body
        elif kind == b"IDAT":
            packed.append(body)
        elif kind == b"IEND":
            break
    if header is None:
        raise PictureError("the PNG has no header")
    width, height, depth, colour, _, _, interlace = header
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(colour)
    if depth != 8 or channels is None or interlace:
        raise PictureError(f"a PNG of this kind is not decoded here (bit depth {depth}, colour type {colour}, interlace {interlace})")
    if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
        raise PictureError(f"the PNG says {width}x{height} pixels")
    try:
        raw = zlib.decompress(b"".join(packed))
    except zlib.error as exc:
        raise PictureError(f"the PNG data cannot be unpacked ({exc})") from None
    stride = width * channels
    if len(raw) != (stride + 1) * height:
        raise PictureError("the PNG data does not match its header")
    rows, prior = [], bytes(stride)
    for y in range(height):
        start = y * (stride + 1)
        prior = _unfilter(raw[start], raw[start + 1:start + 1 + stride], prior, channels)
        rows.append(prior)
    pixels = b"".join(rows)
    if colour == 2:
        return width, height, pixels
    if colour == 6:
        return width, height, _interleave(pixels[0::4], pixels[1::4], pixels[2::4])
    if colour == 3:
        table = palette + bytes(768 - len(palette))
        return width, height, _interleave(pixels.translate(table[0::3]), pixels.translate(table[1::3]), pixels.translate(table[2::3]))
    grey = pixels if colour == 0 else pixels[0::2]
    return width, height, _interleave(grey, grey, grey)


def encode_png(width: int, height: int, rgb: bytes) -> bytes:
    stride = width * 3
    raw = b"".join(b"\x00" + rgb[y * stride:(y + 1) * stride] for y in range(height))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    return (PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def reduce(width: int, height: int, rgb: bytes, factor: int) -> tuple[int, int, bytes]:
    """Every ``factor``-th pixel of every ``factor``-th row."""
    if factor <= 1:
        return width, height, rgb
    stride, rows = width * 3, []
    for y in range(0, height, factor):
        line = rgb[y * stride:(y + 1) * stride]
        rows.append(_interleave(line[0::3 * factor], line[1::3 * factor], line[2::3 * factor]))
    return (width + factor - 1) // factor, len(rows), b"".join(rows)


def _group(colour: bytes) -> int:
    """Colours that differ by less than a sixteenth of the range in every channel are one colour of the map."""
    return (colour[0] >> 4) << 8 | (colour[1] >> 4) << 4 | colour[2] >> 4


def describe(name: str, width: int, height: int, rgb: bytes) -> str:
    """The picture in words a model without eyes can use: its size, its colours by area, and a map of letters
    that shows where each colour is."""
    stride = width * 3
    step = max(1, width // 256, height // 144)
    seen: Counter[bytes] = Counter()
    for y in range(0, height, step):
        line = rgb[y * stride:(y + 1) * stride]
        seen.update(line[x:x + 3] for x in range(0, stride, 3 * step))
    total = sum(seen.values())
    area: Counter[int] = Counter()
    typical: dict[int, bytes] = {}
    for colour, count in seen.most_common():  # commonest first: a group is named after its commonest colour
        area[_group(colour)] += count
        typical.setdefault(_group(colour), colour)
    letters = {group: LETTERS[i] for i, (group, _) in enumerate(area.most_common(len(LETTERS)))}
    columns, rows = min(COLUMNS, width), min(ROWS, height)
    lines = []
    for row in range(rows):
        top, bottom = row * height // rows, max((row + 1) * height // rows, row * height // rows + 1)
        cells = []
        for column in range(columns):
            left, right = column * width // columns, max((column + 1) * width // columns, column * width // columns + 1)
            votes: Counter[int] = Counter()
            for y in range(top, bottom, max(1, (bottom - top) // 4)):
                base = y * stride
                votes.update(_group(rgb[base + x * 3:base + x * 3 + 3]) for x in range(left, right, max(1, (right - left) // 4)))
            cells.append(letters.get(votes.most_common(1)[0][0], "."))
        lines.append("".join(cells))
    legend = ", ".join(f"{letter} #{typical[group].hex()} {100 * area[group] / total:.0f}%" for group, letter in letters.items())
    more = f" and {len(area) - len(letters)} more" if len(area) > len(letters) else ""
    return (f"{name}: {width}x{height} pixels, {len(seen)} different colours among {total} sampled pixels.\n"
            f"Colours by area: {legend}{more}.\n"
            f"Where the colours are ({columns} columns x {rows} rows, top row first; '.' is any other colour):\n"
            + "\n".join(lines))


def view(file: Path, name: str) -> str:
    """What ``view_image`` returns for ``file`` (``name`` is the path as the agent wrote it): a ``ToolOutput``
    with the picture attached, or an ``error: ...`` text."""
    size = file.stat().st_size
    if size > MAX_FILE:
        return f"error: {name} is {size:,} bytes; this tool reads pictures up to {MAX_FILE:,} bytes."
    data = file.read_bytes()
    kind = kind_of(data)
    if kind is None:
        return (f"error: {name} is not a picture this tool reads (PPM P6, PNG, JPEG, GIF, WebP). "
                f"Its first bytes are {data[:8]!r}.")
    if kind not in ("ppm", "png"):
        if len(data) > MAX_BYTES:
            return (f"error: {name} is {len(data):,} bytes; a {kind} file is shown as it is up to {MAX_BYTES:,} bytes. "
                    "Write the picture as PPM or PNG (those are reduced here) or make it smaller.")
        return ToolOutput(f"{name}: a {kind} file of {len(data):,} bytes. It is attached; this format is not described in "
                          "text here.", [Picture(kind, data)])
    try:
        width, height, rgb = read_ppm(data) if kind == "ppm" else read_png(data)
    except PictureError as exc:
        if kind == "png" and len(data) <= MAX_BYTES:  # a PNG of a rarer kind: the model can still look at it
            return ToolOutput(f"{name}: a PNG of {len(data):,} bytes. It is attached; it is not described in text here "
                              f"({exc}).", [Picture("image/png", data)])
        return f"error: {name}: {exc}"
    text = describe(name, width, height, rgb)
    factor = 1
    while max(width, height) > MAX_SIDE * factor:
        factor += 1
    while True:
        w, h, pixels = reduce(width, height, rgb, factor)
        encoded = data if kind == "png" and factor == 1 else encode_png(w, h, pixels)
        if len(encoded) <= MAX_BYTES or factor >= MAX_REDUCTION:
            break
        factor += 1
    if len(encoded) > MAX_BYTES:
        return (f"{text}\nThe picture itself is not attached: reduced to {w}x{h} it still takes {len(encoded):,} bytes "
                f"(limit {MAX_BYTES:,}). Judge from the description, or render a smaller picture.")
    how = f", reduced to {w}x{h} (every {factor}th pixel)" if factor > 1 else ""
    return ToolOutput(f"{text}\nThe picture is attached{how}. {JUDGE}", [Picture("image/png", encoded)])

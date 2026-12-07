"""Pictures for agents: what an image file shows, as text and as the picture itself.

An organization that builds something with a screen has to look at it, and its agents read text: when nobody
can see a frame, a test such as "the picture is not blank" passes for a wrong picture, and so does every
review. ``view`` reads an image file and returns a description any model can read (size, colours, a coarse map
of where the colours are) with the picture attached for the providers that can show it to their model.

Formats: PPM (P6, what a program writes in ten lines) and PNG are decoded here, described, and sent as PNG;
JPEG, GIF and WebP are passed on as they are, without a description. No imaging library is needed.

Limits: the Claude Agent SDK reads the messages of its CLI into a buffer of 1 MB and a tool result comes back
through it in base64, so a picture is attached with at most ``MAX_BYTES`` encoded; a larger one is reduced
(every n-th pixel) until it fits. Beyond ``_MAX_SIDE`` pixels on a side the API reduces a picture itself.
"""

from __future__ import annotations

import struct
import zlib
from collections import Counter
from pathlib import Path

from adw.llm.base import Picture, ToolOutput

MAX_BYTES = 600_000
_MAX_SIDE = 1568
_MAX_PIXELS = 8192 * 8192
MAX_FILE = 64 * 1024 * 1024  # a file larger than this is not read at all
_MAX_REDUCTION = 8
COLUMNS, ROWS = 32, 18
_LETTERS = "abcdefghijkl"
_PPM = "ppm"  # the kinds ``kind_of`` names that are decoded here; every other kind is a media type
_PNG = "png"
_PNG_MEDIA_TYPE = "image/png"
_PPM_MAGIC = b"P6"
_PPM_FIELDS = 4  # of the PPM header: magic, width, height, maximum value
_CHANNEL_MAX = 255  # the maximum value of a channel of 8 bits
_BIT_DEPTH = 8  # bits a channel: the only depth read and written here
# PNG: the types of the chunks read and written, and the layout and size of the header chunk's body
_IHDR, _PLTE, _IDAT, _IEND = b"IHDR", b"PLTE", b"IDAT", b"IEND"
_IHDR_LAYOUT = ">IIBBBBB"  # width, height, bit depth, colour type, compression, filter, interlace
_IHDR_SIZE = 13
# PNG colour types, and the channels a pixel of each has
_GREY, _TRUECOLOUR, _INDEXED, _GREY_ALPHA, _TRUECOLOUR_ALPHA = 0, 2, 3, 4, 6
_CHANNELS = {_GREY: 1, _TRUECOLOUR: 3, _INDEXED: 1, _GREY_ALPHA: 2, _TRUECOLOUR_ALPHA: 4}
# PNG row filters
_FILTER_NONE, _FILTER_SUB, _FILTER_UP, _FILTER_AVERAGE, _FILTER_PAETH = 0, 1, 2, 3, 4
_PALETTE_BYTES = 768  # a full palette: 256 entries of three bytes
_COMPRESSION_LEVEL = 6  # zlib level of the pixels of a PNG written here
_SAMPLE_COLUMNS, _SAMPLE_ROWS = 256, 144  # at most this many pixels a row and a column are counted
_CELL_SAMPLES = 4  # pixels along each side of a cell of the map that vote for its colour
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Added to every description: a count of distinct colours reads like a verification and is none.
JUDGE = ("Say what it shows (which shapes, where) and compare that with what was to be drawn: the number of colours "
         "says nothing about whether it is the right picture.")


class PictureError(ValueError):
    """The file is not a picture that can be read here; the message says why."""


def kind_of(data: bytes) -> str | None:
    """``ppm``, ``png`` or the media type of a format that is passed on as it is; None for anything else."""
    if data[:2] == _PPM_MAGIC and data[2:3].isspace():
        return _PPM
    if data[:8] == PNG_SIGNATURE:
        return _PNG
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _read_ppm(data: bytes) -> tuple[int, int, bytes]:
    """Width, height and RGB bytes of a binary PPM (P6, 8 bits a channel; comments are allowed in the header)."""
    fields: list[bytes] = []
    pos = 0
    while len(fields) < _PPM_FIELDS:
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
    if fields[0] != _PPM_MAGIC or top != _CHANNEL_MAX:
        raise PictureError(f"only binary PPM with 8 bits a channel is read (P6 with maximum 255), not {fields[0].decode('ascii', 'replace')} with {top}")
    size = width * height * 3
    if width <= 0 or height <= 0 or width * height > _MAX_PIXELS or len(data) - pos < size:
        raise PictureError(f"the PPM says {width}x{height} pixels and holds {max(len(data) - pos, 0)} of the {max(size, 0)} bytes that needs")
    return width, height, data[pos:pos + size]


def _unfilter(kind: int, line: bytes, prior: bytes, step: int) -> bytes:
    if kind == _FILTER_NONE:
        return line
    if kind == _FILTER_UP:
        return bytes((a + b) & 255 for a, b in zip(line, prior, strict=True))
    out = bytearray(line)
    if kind == _FILTER_SUB:
        for i in range(step, len(out)):
            out[i] = (out[i] + out[i - step]) & 255
    elif kind == _FILTER_AVERAGE:
        for i in range(len(out)):
            out[i] = (out[i] + (((out[i - step] if i >= step else 0) + prior[i]) >> 1)) & 255
    elif kind == _FILTER_PAETH:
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
        if kind == _IHDR and len(body) == _IHDR_SIZE:
            header = struct.unpack(_IHDR_LAYOUT, body)
        elif kind == _PLTE:
            palette = body
        elif kind == _IDAT:
            packed.append(body)
        elif kind == _IEND:
            break
    if header is None:
        raise PictureError("the PNG has no header")
    width, height, depth, colour, _, _, interlace = header
    channels = _CHANNELS.get(colour)
    if depth != _BIT_DEPTH or channels is None or interlace:
        raise PictureError(f"a PNG of this kind is not decoded here (bit depth {depth}, colour type {colour}, interlace {interlace})")
    if width <= 0 or height <= 0 or width * height > _MAX_PIXELS:
        raise PictureError(f"the PNG says {width}x{height} pixels")
    stride = width * channels
    expected = (stride + 1) * height
    unpacker = zlib.decompressobj()
    try:  # one byte past what the header names: data that unpacks to more is not held in memory
        raw = unpacker.decompress(b"".join(packed), expected + 1)
    except zlib.error as exc:
        raise PictureError(f"the PNG data cannot be unpacked ({exc})") from None
    if not unpacker.eof and len(raw) <= expected:
        raise PictureError("the PNG data cannot be unpacked (it is incomplete or truncated)")
    if len(raw) != expected:
        raise PictureError("the PNG data does not match its header")
    rows, prior = [], bytes(stride)
    for y in range(height):
        start = y * (stride + 1)
        prior = _unfilter(raw[start], raw[start + 1:start + 1 + stride], prior, channels)
        rows.append(prior)
    pixels = b"".join(rows)
    if colour == _TRUECOLOUR:
        return width, height, pixels
    if colour == _TRUECOLOUR_ALPHA:
        return width, height, _interleave(pixels[0::4], pixels[1::4], pixels[2::4])
    if colour == _INDEXED:
        table = (palette + bytes(_PALETTE_BYTES))[:_PALETTE_BYTES]  # a full palette, whatever length the file gave
        return width, height, _interleave(pixels.translate(table[0::3]), pixels.translate(table[1::3]), pixels.translate(table[2::3]))
    grey = pixels if colour == _GREY else pixels[0::2]
    return width, height, _interleave(grey, grey, grey)


def encode_png(width: int, height: int, rgb: bytes) -> bytes:
    stride = width * 3
    raw = b"".join(b"\x00" + rgb[y * stride:(y + 1) * stride] for y in range(height))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    return (PNG_SIGNATURE + chunk(_IHDR, struct.pack(_IHDR_LAYOUT, width, height, _BIT_DEPTH, _TRUECOLOUR, 0, 0, 0))
            + chunk(_IDAT, zlib.compress(raw, _COMPRESSION_LEVEL)) + chunk(_IEND, b""))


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
    step = max(1, width // _SAMPLE_COLUMNS, height // _SAMPLE_ROWS)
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
    letters = {group: _LETTERS[i] for i, (group, _) in enumerate(area.most_common(len(_LETTERS)))}
    columns, rows = min(COLUMNS, width), min(ROWS, height)
    lines = []
    for row in range(rows):
        top, bottom = row * height // rows, max((row + 1) * height // rows, row * height // rows + 1)
        cells = []
        for column in range(columns):
            left, right = column * width // columns, max((column + 1) * width // columns, column * width // columns + 1)
            votes: Counter[int] = Counter()
            for y in range(top, bottom, max(1, (bottom - top) // _CELL_SAMPLES)):
                base = y * stride
                votes.update(_group(rgb[base + x * 3:base + x * 3 + 3]) for x in range(left, right, max(1, (right - left) // _CELL_SAMPLES)))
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
    if kind not in (_PPM, _PNG):
        if len(data) > MAX_BYTES:
            return (f"error: {name} is {len(data):,} bytes; a {kind} file is shown as it is up to {MAX_BYTES:,} bytes. "
                    "Write the picture as PPM or PNG (those are reduced here) or make it smaller.")
        return ToolOutput(f"{name}: a {kind} file of {len(data):,} bytes. It is attached; this format is not described in "
                          "text here.", [Picture(kind, data)])
    try:
        width, height, rgb = _read_ppm(data) if kind == _PPM else read_png(data)
    except PictureError as exc:
        if kind == _PNG and len(data) <= MAX_BYTES:  # a PNG of a rarer kind: the model can still look at it
            return ToolOutput(f"{name}: a PNG of {len(data):,} bytes. It is attached; it is not described in text here "
                              f"({exc}).", [Picture(_PNG_MEDIA_TYPE, data)])
        return f"error: {name}: {exc}"
    text = describe(name, width, height, rgb)
    factor = 1
    while max(width, height) > _MAX_SIDE * factor:
        factor += 1
    while True:
        w, h, pixels = reduce(width, height, rgb, factor)
        encoded = data if kind == _PNG and factor == 1 else encode_png(w, h, pixels)
        if len(encoded) <= MAX_BYTES or factor >= _MAX_REDUCTION:
            break
        factor += 1
    if len(encoded) > MAX_BYTES:
        return (f"{text}\nThe picture itself is not attached: reduced to {w}x{h} it still takes {len(encoded):,} bytes "
                f"(limit {MAX_BYTES:,}). Judge from the description, or render a smaller picture.")
    how = f", reduced to {w}x{h} (every {factor}th pixel)" if factor > 1 else ""
    return ToolOutput(f"{text}\nThe picture is attached{how}. {JUDGE}", [Picture(_PNG_MEDIA_TYPE, encoded)])

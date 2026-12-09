"""Pictures for agents (src.tools.pictures, the ``view_image`` tool) and their way to a model.

The third test run's organization tested its renderer with "the picture is not blank". The renderer drew
triangles across the frame where a tile map belonged; the test passed and so did every review, because no agent
could look at the frame."""

from __future__ import annotations

import base64
import os
import struct
import tracemalloc
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.agents.executor import PICTURE_NOT_SHOWN, AgentExecutor, ToolLoopGuard, guarded_call
from src.agents.schemas import ReviewDecision
from src.domain.envelope import Verdict
from src.llm import anthropic_provider
from src.llm.base import ChatMessage, Picture, ToolOutput, keep_pictures, pictures_of
from src.llm.catalog import ModelCatalog, ModelInfo
from src.llm.claude_code_provider import ClaudeCodeProvider
from src.llm.fake_provider import FakeProvider
from src.tools import pictures
from src.tools.base import MAX_TOOL_OUTPUT, Tool, ToolBox, ToolDenied, schema
from src.tools.fs import fs_tools

CAT = ModelCatalog([ModelInfo(id="m", provider="fake", performance_score=50, price_in=1, price_out=2),
                    ModelInfo(id="c", provider="cc", performance_score=50, price_in=1, price_out=2)])
FLOOR, OTHER, ORE, BELT = b"\x28\x35\x28", b"\x30\x3d\x33", b"\x8c\x6b\x4c", b"\x4c\x4c\x54"


def tile_map(width: int = 320, height: int = 180, tile: int = 20) -> bytes:
    """A checkerboard floor with an ore patch at the top left and a belt across the middle, as RGB bytes."""
    rows = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            colour = FLOOR if (x // tile + y // tile) % 2 == 0 else OTHER
            if x < 3 * tile and y < 3 * tile:
                colour = ORE
            if height // 2 <= y < height // 2 + tile and 4 * tile <= x < 12 * tile:
                colour = BELT
            row += colour
        rows.append(bytes(row))
    return b"".join(rows)


def ppm(width: int, height: int, rgb: bytes) -> bytes:
    return f"P6\n# written by a test\n{width} {height}\n255\n".encode() + rgb


def png(width: int, height: int, raw_rows: list[bytes], colour: int, palette: bytes = b"", interlace: int = 0,
        cut: int = 0) -> bytes:
    """A PNG from scanlines that already carry their filter byte. ``cut`` bytes are left off the end of the
    packed data."""
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    packed = zlib.compress(b"".join(raw_rows))
    return (pictures.PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, colour, 0, 0, interlace))
            + (chunk(b"PLTE", palette) if palette else b"") + chunk(b"IDAT", packed[:len(packed) - cut])
            + chunk(b"IEND", b""))


def filtered(kind: int, line: bytes, prior: bytes, step: int) -> bytes:
    """One scanline as a PNG encoder would write it with filter ``kind``."""
    out = bytearray()
    for i, value in enumerate(line):
        a = line[i - step] if i >= step else 0
        b = prior[i]
        c = prior[i - step] if i >= step else 0
        p = a + b - c
        paeth = a if abs(p - a) <= abs(p - b) and abs(p - a) <= abs(p - c) else b if abs(p - b) <= abs(p - c) else c
        out.append((value - (0, a, b, (a + b) >> 1, paeth)[kind]) & 255)
    return bytes([kind]) + bytes(out)


def test_a_rendered_picture_is_described_and_attached(tmp_path: Path):
    width, height = 320, 180
    rgb = tile_map(width, height)
    (tmp_path / "shot.ppm").write_bytes(ppm(width, height, rgb))
    out = pictures.view(tmp_path / "shot.ppm", "build/shot.ppm")
    assert isinstance(out, ToolOutput) and [p.media_type for p in out.pictures] == ["image/png"]
    assert pictures.read_png(out.pictures[0].data) == (width, height, rgb)  # what the model sees is what was drawn
    lines = out.splitlines()
    assert lines[0] == "build/shot.ppm: 320x180 pixels, 4 different colours among 57600 sampled pixels."
    assert lines[1].startswith("Colours by area: a #") and "c #8c6b4c 6%, d #4c4c54 6%." in lines[1]
    grid = lines[3:21]
    assert len(grid) == 18 and all(len(row) == 32 for row in grid)
    # a Worker shown the broken frame reported "rendering verified: 6564 distinct colours"
    assert lines[-1] == f"The picture is attached. {pictures.JUDGE}" and "the number of colours says nothing" in pictures.JUDGE
    letter = {entry.split()[1]: entry.split()[0] for entry in lines[1].removeprefix("Colours by area: ").rstrip(".").split(", ")}
    ore, belt, floor = letter["#8c6b4c"], letter["#4c4c54"], {letter["#283528"], letter["#303d33"]}
    assert all(row[:6] == ore * 6 for row in grid[:6]) and ore not in "".join(grid[7:])  # the patch is where it was drawn
    assert grid[9][8:24] == belt * 16 and belt not in grid[5] + grid[12]
    assert set(grid[15]) == floor == {"a", "b"} and grid[15][:8] in ("aabbaabb", "bbaabbaa")  # a checkerboard reads as one


def test_png_files_of_every_filter_and_colour_kind_are_read(tmp_path: Path):
    width, height = 16, 9
    rgb = bytes((x * 13 + y * 7 + c * 31) & 255 for y in range(height) for x in range(width) for c in range(3))
    rows = [rgb[y * width * 3:(y + 1) * width * 3] for y in range(height)]
    for kind in range(5):
        raw = [filtered(kind, row, rows[y - 1] if y else bytes(width * 3), 3) for y, row in enumerate(rows)]
        assert pictures.read_png(png(width, height, raw, 2)) == (width, height, rgb), kind
    rgba = b"".join(rgb[i:i + 3] + b"\x80" for i in range(0, len(rgb), 3))
    assert pictures.read_png(png(width, height, [b"\x00" + rgba[y * width * 4:(y + 1) * width * 4] for y in range(height)], 6))[2] == rgb
    grey = bytes(range(width * height))
    assert pictures.read_png(png(width, height, [b"\x00" + grey[y * width:(y + 1) * width] for y in range(height)], 0))[2] == \
        b"".join(bytes([v, v, v]) for v in grey)
    two = b"".join(bytes([v, 255]) for v in grey)
    assert pictures.read_png(png(width, height, [b"\x00" + two[y * width * 2:(y + 1) * width * 2] for y in range(height)], 4))[2] == \
        b"".join(bytes([v, v, v]) for v in grey)
    indexed = bytes((x + y) % 3 for y in range(height) for x in range(width))
    palette = b"\xff\x00\x00\x00\xff\x00\x00\x00\xff"
    indexed_rows = [b"\x00" + indexed[y * width:(y + 1) * width] for y in range(height)]
    assert pictures.read_png(png(width, height, indexed_rows, 3, palette))[2] == \
        b"".join(palette[i * 3:i * 3 + 3] for i in indexed)
    oversized = palette + bytes(900 - len(palette))  # more entries than the 256 an index can name
    assert pictures.read_png(png(width, height, indexed_rows, 3, oversized)) == pictures.read_png(png(width, height, indexed_rows, 3, palette))
    # a PNG file is attached as it is and described; one of a kind that is not decoded here is still attached
    plain = pictures.encode_png(width, height, rgb)
    (tmp_path / "a.png").write_bytes(plain)
    out = pictures.view(tmp_path / "a.png", "a.png")
    assert out.pictures[0].data == plain and out.startswith("a.png: 16x9 pixels")
    (tmp_path / "i.png").write_bytes(png(width, height, [b"\x00" + r for r in rows], 2, interlace=1))
    out = pictures.view(tmp_path / "i.png", "i.png")
    assert pictures_of(out) and "not described in text here" in out and "interlace 1" in out


def test_png_data_is_unpacked_no_further_than_the_size_its_header_names():
    """A file within ``MAX_FILE`` can unpack to a thousand times its size. The header names the size before
    anything is unpacked, so data that unpacks to more is refused without being held in memory."""
    unpacked = 32 * 1024 * 1024
    oversized = png(1, 1, [bytes(unpacked)], 2)  # the header names 4 bytes
    assert len(oversized) < unpacked // 500
    tracemalloc.start()
    try:
        with pytest.raises(pictures.PictureError, match="does not match its header"):
            pictures.read_png(oversized)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < unpacked // 32
    row = b"\x00" + bytes(range(6))
    assert pictures.read_png(png(2, 1, [row], 2)) == (2, 1, bytes(range(6)))
    with pytest.raises(pictures.PictureError, match="does not match its header"):
        pictures.read_png(png(2, 2, [row], 2))  # complete data of one row where the header names two
    with pytest.raises(pictures.PictureError, match="cannot be unpacked"):
        pictures.read_png(png(2, 1, [row], 2, cut=4))  # the end of the packed data is missing


def test_a_picture_too_large_for_a_tool_result_is_reduced_and_what_is_no_picture_is_said(tmp_path: Path, monkeypatch):
    """Measured on the test host: a tool result with a 2.7 MB picture ends the Claude Code session ("JSON message
    exceeded maximum buffer size of 1048576 bytes")."""
    width, height = 800, 450
    noise = os.urandom(width * height * 3)  # does not compress: 1 MB as PNG
    (tmp_path / "noise.ppm").write_bytes(ppm(width, height, noise))
    out = pictures.view(tmp_path / "noise.ppm", "noise.ppm")
    shown = out.pictures[0].data
    assert len(shown) <= pictures.MAX_BYTES
    assert out.splitlines()[-1].startswith("The picture is attached, reduced to 400x225 (every 2th pixel). Say what it shows")
    assert pictures.read_png(shown) == pictures.reduce(width, height, noise, 2)
    assert pictures.reduce(5, 3, bytes(range(45)), 2) == (3, 2, bytes([0, 1, 2, 6, 7, 8, 12, 13, 14, 30, 31, 32, 36, 37, 38, 42, 43, 44]))
    wide = bytes(3 * 4000 * 2)
    (tmp_path / "wide.ppm").write_bytes(ppm(4000, 2, wide))
    assert "reduced to 1334x1 (every 3th pixel)" in pictures.view(tmp_path / "wide.ppm", "wide.ppm")  # the API's own limit
    # passed on as they are: small enough, or refused with what to do
    (tmp_path / "a.jpg").write_bytes(b"\xff\xd8\xff\xe0" + bytes(100))
    out = pictures.view(tmp_path / "a.jpg", "a.jpg")
    assert out.pictures == (Picture("image/jpeg", b"\xff\xd8\xff\xe0" + bytes(100)),) and "not described in text" in out
    (tmp_path / "big.jpg").write_bytes(b"\xff\xd8\xff\xe0" + bytes(pictures.MAX_BYTES))
    big = pictures.view(tmp_path / "big.jpg", "big.jpg")
    assert big.startswith("error: big.jpg is 600,004 bytes") and not pictures_of(big)
    for name, data, said in (("notes.txt", b"hello world\n", "is not a picture this tool reads"),
                             ("cut.ppm", b"P6\n4 4\n255\n" + bytes(10), "holds 10 of the 48 bytes"),
                             ("deep.ppm", b"P6\n1 1\n65535\n" + bytes(6), "8 bits a channel"),
                             ("bad.png", pictures.PNG_SIGNATURE + bytes(pictures.MAX_BYTES), "the PNG has no header")):
        (tmp_path / name).write_bytes(data)
        result = pictures.view(tmp_path / name, name)
        assert result.startswith(f"error: {name}") and said in result and not pictures_of(result), name
    assert [pictures.kind_of(d) for d in (b"P6\n", b"P3\n", b"GIF89a..", b"RIFF\0\0\0\0WEBPVP8 ", b"")] == \
        ["ppm", None, "image/gif", "image/webp", None]
    monkeypatch.setattr(pictures, "MAX_FILE", 100)  # a file of no use as a picture is not read into memory
    assert pictures.view(tmp_path / "noise.ppm", "noise.ppm").startswith("error: noise.ppm is 1,080,035 bytes; this tool reads pictures up to 100 bytes")


async def test_the_tool_stays_inside_the_worktree_and_its_pictures_survive_the_way_to_the_model(tmp_path: Path):
    root = tmp_path / "wt"
    (root / "build").mkdir(parents=True)
    (root / "build" / "shot.ppm").write_bytes(ppm(32, 18, tile_map(32, 18, 2)))
    (tmp_path / "secret.ppm").write_bytes(ppm(1, 1, b"\x01\x02\x03"))
    assert "view_image" in [t.name for t in fs_tools(root, writable=False)]  # whoever may read may look
    box = ToolBox("wkr:develop/qa/alice", fs_tools(root, writable=True))
    out = await box.call("view_image", {"path": "build/shot.ppm"})
    assert pictures_of(out) and out.startswith("build/shot.ppm: 32x18 pixels")
    assert (await box.call("view_image", {"path": "build/none.ppm"})) == "error: build/none.ppm does not exist"
    # outside the worktree nothing is read. Workers rendered to /tmp, were told only that paths must be relative,
    # and submitted "rendering verified" without having looked: the answer now says where the picture has to be
    for outside, why in (("../secret.ppm", "path escapes the worktree"), ("/tmp/w1.ppm", "paths must be relative to the repository root"),
                         (".git/HEAD", ".git is not accessible")):
        refused = await box.call("view_image", {"path": outside})
        assert refused.startswith(f"error: {why}") and not pictures_of(refused), outside
        assert "have the program write the picture there (for example `build/shot.ppm`)" in refused
    with pytest.raises(ToolDenied):
        await box.call("read_file", {"path": "../secret.ppm"})
    # a result that is cut or gets a note of the guard appended keeps its pictures
    picture = Picture("image/png", b"png")

    async def long_look() -> str:
        return ToolOutput("x" * (MAX_TOOL_OUTPUT + 10), [picture])

    cut = await ToolBox("a", [Tool("look", "d", schema({}), long_look)]).call("look", {})
    assert pictures_of(cut) == (picture,) and "truncated 10 characters" in cut
    assert keep_pictures("plain", "text") == "text" and type(keep_pictures("plain", "text")) is str
    guard = ToolLoopGuard(repeat_limit=3, idle_limit=1, writable=True)
    noted, is_error = await guarded_call(guard, box, "view_image", {"path": "build/shot.ppm"})
    assert not is_error and "[adw] 1 calls in a row" in noted and len(pictures_of(noted)) == 1


async def test_a_model_that_can_see_gets_the_picture_and_one_that_cannot_is_told_so(tmp_path: Path):
    (tmp_path / "shot.ppm").write_bytes(ppm(32, 18, tile_map(32, 18, 2)))
    box = ToolBox("wkr:develop/qa/alice", fs_tools(tmp_path, writable=False))

    # Claude through Claude Code: the tool result carries an image block (measured: the model then describes it)
    real = pytest.importorskip("claude_agent_sdk", reason="claude-agent-sdk (the claude-code extra) is not installed")
    seen: dict = {}

    def tool(name, description, input_schema):
        def wrap(fn):
            seen[name] = fn
            return real.tool(name, description, input_schema)(fn)
        return wrap

    class Client:
        def __init__(self, options):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def query(self, prompt):
            pass

        async def receive_response(self):
            seen["result"] = await seen["view_image"]({"path": "shot.ppm"})
            await seen["submit"]({"verdict": "APPROVE", "comments": "a tile map"})
            yield real.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                                     session_id="s", usage={"input_tokens": 10, "output_tokens": 2}, total_cost_usd=0.001,
                                     stop_reason="end_turn", result="")

    sdk = SimpleNamespace(tool=tool, create_sdk_mcp_server=real.create_sdk_mcp_server, ClaudeAgentOptions=real.ClaudeAgentOptions,
                          ClaudeSDKClient=Client, RateLimitEvent=real.RateLimitEvent, ResultMessage=real.ResultMessage)
    out, _ = await AgentExecutor({"cc": ClaudeCodeProvider(sdk=sdk)}, CAT).run(
        agent="a", model="c", system="s", prompt="look at shot.ppm", output=ReviewDecision, toolbox=box)
    assert out.verdict == Verdict.APPROVE
    text, image = seen["result"]["content"]
    assert text["type"] == "text" and type(text["text"]) is str and text["text"].startswith("shot.ppm: 32x18 pixels")
    assert image["type"] == "image" and image["mimeType"] == "image/png"
    assert pictures.read_png(base64.b64decode(image["data"]))[:2] == (32, 18) and PICTURE_NOT_SHOWN not in text["text"]

    # the Anthropic API: the picture is a block of the tool result
    shown = await box.call("view_image", {"path": "shot.ppm"})
    wire = anthropic_provider._to_wire([ChatMessage(role="tool", tool_call_id="t1", content=shown),
                                        ChatMessage(role="tool", tool_call_id="t2", content="plain")])
    first, second = wire[0]["content"]
    assert [b["type"] for b in first["content"]] == ["text", "image"] and second["content"] == "plain"
    assert first["content"][1]["source"] == {"type": "base64", "media_type": "image/png",
                                             "data": base64.b64encode(pictures_of(shown)[0].data).decode()}
    assert anthropic_provider.AnthropicProvider.shows_pictures and not FakeProvider.shows_pictures

    # a provider that passes only text: the model learns that it did not see the picture
    def responder(request, step):
        if step == 0:
            return [("view_image", {"path": "shot.ppm"})]
        result = request.messages[-1].content
        assert result.startswith("shot.ppm: 32x18 pixels") and result.endswith(PICTURE_NOT_SHOWN)
        return [("submit", {"verdict": "FEEDBACK", "comments": "judged from the description"})]

    out, _ = await AgentExecutor({"fake": FakeProvider(responder)}, CAT).run(
        agent="a", model="m", system="s", prompt="look at shot.ppm", output=ReviewDecision, toolbox=box)
    assert out.verdict == Verdict.FEEDBACK

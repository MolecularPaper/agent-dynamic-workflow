"""Helpers shared by the third test run's operator scripts (no third-party imports)."""

from __future__ import annotations

import json
import os
import re
import shlex
import struct
import subprocess
import sys
import zlib
from datetime import UTC, datetime
from pathlib import Path

USERINFO = re.compile(r"(?<=://)[^/\s@]+@")  # user:token@ in a url
SECRET_VALUE = re.compile(r"\b(sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,})")
BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.I)
PAUSE = "paused.json"  # in $T3_HOME/watchdog: the operator's pause in force (watchdog.py --pause / --resume)
UNDECIDED = 75  # exit code of a check that reached no verdict (EX_TEMPFAIL): the gate neither passes nor fails on it


def now() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime | None = None) -> str:
    return (moment or now()).isoformat(timespec="seconds")


def pause_in_force(home: Path) -> dict | None:
    """The operator's pause, ``{"at", "reason", "runtime"}``, or None. ``runtime`` is ``stopped`` (the
    organization does not work either) or ``running`` (it works on; only starting, gating and merging wait).
    A marker that cannot be read still pauses everything: whoever wrote it wanted nothing to move."""
    path = Path(home) / "watchdog" / PAUSE
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    return data if isinstance(data, dict) else {"at": None, "reason": "(읽을 수 없는 일시정지 표시)", "runtime": "stopped"}


def look_criteria(plan: dict, milestone_id: str | None) -> list[str]:
    """What must be on the screen at a milestone: the plan's standing criteria (``look.always``) and those of
    every milestone up to and including this one. What an earlier milestone put on the screen stays there."""
    criteria = [str(c).strip() for c in (plan.get("look") or {}).get("always") or []]
    for milestone in plan.get("milestones") or []:
        criteria += [str(c).strip() for c in milestone.get("look") or []]
        if milestone.get("id") == milestone_id:
            break
    return [c for c in criteria if c] if plan.get("look") else []


def scrub(text: str) -> str:
    """Remove what must never reach a log, a report or a pushed file: credentials in URLs, bearer tokens and
    strings shaped like provider keys."""
    return SECRET_VALUE.sub("<redacted>", BEARER.sub("Bearer <redacted>", USERINFO.sub("", text)))


def run(argv: list[str] | str, *, cwd: str | Path | None = None, timeout: float = 600,
        env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run a command without a shell; returns ``(exit code, combined output)``. A timeout is exit code 124 and a
    command that cannot be started 127, both with the reason as output: the caller records failures, it never
    raises on them."""
    args = shlex.split(argv) if isinstance(argv, str) else list(argv)
    try:
        proc = subprocess.run(args, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}, check=False)
    except subprocess.TimeoutExpired as exc:
        partial = (exc.stdout or b"") if isinstance(exc.stdout, bytes) else (exc.stdout or "").encode()
        return 124, partial.decode("utf-8", "replace") + f"\n[timed out after {timeout:.0f}s]"
    except OSError as exc:
        return 127, f"[cannot run {args[0]}: {exc}]"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


# ---------------------------------------------------------------------------- pictures
def ppm_pixels(path: str | Path) -> tuple[int, int, bytes]:
    """``(width, height, RGB bytes)`` of a binary PPM (P6, 8 bits per channel: what the game's --screenshot
    writes). ``#`` comments in the header are allowed, as the format allows them."""
    data = Path(path).read_bytes()
    fields: list[bytes] = []
    pos = 0
    while len(fields) < 4:  # magic, width, height, maxval
        while data[pos:pos + 1].isspace():
            pos += 1
        if data[pos:pos + 1] == b"#":
            pos = data.index(b"\n", pos) + 1
            continue
        end = pos
        while end < len(data) and not data[end:end + 1].isspace():
            end += 1
        if end == pos:
            raise ValueError(f"{path}: truncated PPM header")
        fields.append(data[pos:end])
        pos = end
    if fields[0] != b"P6" or fields[3] != b"255":
        raise ValueError(f"{path}: not an 8-bit binary PPM (P6)")
    width, height = int(fields[1]), int(fields[2])
    pixels = data[pos + 1:pos + 1 + width * height * 3]
    if len(pixels) < width * height * 3:
        raise ValueError(f"{path}: {len(pixels)} bytes of pixels for {width}x{height}")
    return width, height, pixels


def ppm_to_png(src: str | Path, dst: str | Path) -> tuple[int, int]:
    """Convert a binary PPM to a PNG (no imaging library needed on the host)."""
    width, height, pixels = ppm_pixels(src)
    rows = b"".join(b"\x00" + pixels[y * width * 3:(y + 1) * width * 3] for y in range(height))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    Path(dst).write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                          + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))
    return width, height


def picture_stats(path: str | Path) -> dict[str, int]:
    """Width, height and the number of distinct colours of a PPM (sampled): a picture of one colour is a blank
    screen."""
    width, height, pixels = ppm_pixels(path)
    step = 3 * max(1, (width * height) // 20000)
    return {"width": width, "height": height, "colours": len({pixels[i:i + 3] for i in range(0, len(pixels), step)})}


# ---------------------------------------------------------------------------- executable formats
MACHO_CPU = {0x01000007: "x86_64", 0x0100000C: "arm64"}


def binary_format(path: str | Path) -> tuple[str, list[str]]:
    """``(format, architectures)`` of an executable: ``elf``, ``pe`` or ``macho`` (a universal binary lists every
    slice), or ``("unknown", [])``."""
    data = Path(path).read_bytes()[:4096]
    if data[:4] == b"\x7fELF":
        machine = struct.unpack_from("<H", data, 18)[0]
        return "elf", [{62: "x86_64", 183: "arm64"}.get(machine, f"machine-{machine}")]
    if data[:2] == b"MZ" and len(data) >= 0x40:
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        if data[pe:pe + 4] == b"PE\0\0":
            machine = struct.unpack_from("<H", data, pe + 4)[0]
            return "pe", [{0x8664: "x86_64", 0xAA64: "arm64"}.get(machine, f"machine-{machine:#x}")]
    if data[:4] == b"\xcf\xfa\xed\xfe":
        return "macho", [MACHO_CPU.get(struct.unpack_from("<I", data, 4)[0], "unknown")]
    if data[:4] == b"\xca\xfe\xba\xbe":
        count = struct.unpack_from(">I", data, 4)[0]
        if count <= 8:  # a Java class file shares the magic; its "count" is a version number in the thousands
            return "macho", [MACHO_CPU.get(struct.unpack_from(">I", data, 8 + i * 20)[0], "unknown") for i in range(count)]
    return "unknown", []


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "ppm2png":
        print("{}x{}".format(*ppm_to_png(sys.argv[2], sys.argv[3])))
    else:
        sys.exit("usage: lib.py ppm2png <in.ppm> <out.png>")

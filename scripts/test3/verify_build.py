#!/usr/bin/env python3
"""Check the game's release archives for the three platforms (third test run).

The final builds must exist for Linux, Windows and macOS, and they are produced on one Linux host without
GitHub Actions. What can be proven there is proven; what cannot is said so in the result, never implied:

- every archive exists, holds the executable in the expected place, and the executable has the format and
  architecture of its platform (ELF x86_64, PE32+ x86_64, Mach-O arm64 and x86_64);
- the Linux build is run: the simulation without a window, and an off-screen picture on the software Vulkan
  driver (lavapipe);
- the Windows build is run the same way under Wine when Wine is installed;
- the macOS bundle cannot be executed on Linux: its layout (Info.plist, the executable, the bundled GLFW and
  MoltenVK libraries) and formats are checked, and the result carries ``executed: false`` for it.

    verify_build.py --dist dist [--json out.json] [--shots dir]      exit 0: nothing failed
    verify_build.py --formats file=elf:x86_64 ...                     format check only (toolchain self-test)
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import binary_format, picture_stats, ppm_to_png, run  # noqa: E402

GAME = "autofactory"
APP = "AutoFactory.app"
HEADLESS = ["--headless", "--ticks", "300", "--seed", "1"]
SHOT = ["--screenshot", "{out}", "--ticks", "120", "--seed", "1"]


def find_archive(dist: Path, platform: str) -> Path | None:
    suffixes = (".tar.gz", ".tgz", ".zip")
    found = sorted(p for p in dist.iterdir() if platform in p.name.lower() and p.name.lower().endswith(suffixes))
    return found[-1] if found else None


def extract(archive: Path, target: Path) -> None:
    """Unpack an archive whose members stay inside ``target`` (a path that climbs out is an error)."""
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    if archive.name.lower().endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                dest = (target / info.filename).resolve()
                if root != dest and root not in dest.parents:
                    raise ValueError(f"{archive.name}: member {info.filename!r} leaves the archive root")
                z.extract(info, target)
                mode = (info.external_attr >> 16) & 0o777  # zipfile drops the permission bits
                if mode and not info.is_dir():
                    dest.chmod(mode)
    else:
        with tarfile.open(archive) as t:
            t.extractall(target, filter="data")


def locate(root: Path, name: str) -> Path | None:
    hits = sorted((p for p in root.rglob(name) if p.is_file()), key=lambda p: len(p.parts))
    return hits[0] if hits else None


def lavapipe_icd() -> str | None:
    found = sorted(Path("/usr/share/vulkan/icd.d").glob("lvp_icd*.json")) if Path("/usr/share/vulkan/icd.d").is_dir() else []
    return str(found[0]) if found else None


def wine_binary() -> str | None:
    for name in ("wine64", "wine"):
        if shutil.which(name):
            return shutil.which(name)
    return "/usr/lib/wine/wine64" if Path("/usr/lib/wine/wine64").exists() else None


def host_runs_x86_64() -> bool:
    """The Linux and Windows builds are x86_64 programs: an arm64 host (a free Ampere machine) cannot start them
    without an emulator, and a build that was not run must not be reported as run."""
    return platform.machine().lower() in ("x86_64", "amd64")


NOT_X86 = ("this host is not x86_64, so the x86_64 build was checked by format only and was not run (install "
           "qemu-user with binfmt, or verify on an x86_64 machine)")


def run_game(prefix: list[str], exe: Path, shots: Path | None, label: str, env: dict[str, str]) -> dict:
    """Run the simulation without a window and take one off-screen picture; returns what happened."""
    out: dict = {"executed": True}
    code, text = run([*prefix, str(exe), *HEADLESS], cwd=exe.parent, timeout=600, env=env)
    out["headless"] = {"exit_code": code, "output": text[-600:]}
    shot = exe.parent / f"verify-{label}.ppm"
    code, text = run([*prefix, str(exe), *[a.format(out=shot.name) for a in SHOT]], cwd=exe.parent, timeout=600, env=env)
    out["screenshot"] = {"exit_code": code, "output": text[-600:]}
    if code == 0 and shot.exists():
        try:
            stats = picture_stats(shot)
            out["screenshot"].update(stats)
            if stats["colours"] < 2:
                out["screenshot"]["problem"] = "the picture has a single colour (a blank screen)"
            if shots is not None:
                shots.mkdir(parents=True, exist_ok=True)
                ppm_to_png(shot, shots / f"{label}.png")
                out["screenshot"]["png"] = str(shots / f"{label}.png")
        except (ValueError, IndexError, OSError) as exc:
            out["screenshot"]["problem"] = f"unreadable picture: {exc}"
    elif code == 0:
        out["screenshot"]["problem"] = "exit code 0 but no picture was written"
    return out


def failed(entry: dict) -> list[str]:
    """The reasons a platform entry does not pass."""
    problems = list(entry.get("problems", []))
    for step in ("headless", "screenshot"):
        result = entry.get(step)
        if result is None:
            continue
        if result["exit_code"] != 0:
            problems.append(f"{step}: exit code {result['exit_code']}")
        if result.get("problem"):
            problems.append(f"{step}: {result['problem']}")
    return problems


def check_linux(dist: Path, work: Path, shots: Path | None) -> dict:
    archive = find_archive(dist, "linux")
    if archive is None:
        return {"problems": ["no linux archive in dist/"]}
    extract(archive, work / "linux")
    exe = locate(work / "linux", GAME)
    if exe is None:
        return {"archive": archive.name, "problems": [f"no `{GAME}` executable in the archive"]}
    fmt, archs = binary_format(exe)
    entry: dict = {"archive": archive.name, "executable": str(exe.relative_to(work / "linux")), "format": fmt, "architectures": archs,
                   "problems": [] if (fmt, archs) == ("elf", ["x86_64"]) else [f"expected an ELF x86_64 executable, found {fmt} {archs}"]}
    icd = lavapipe_icd()
    if entry["problems"]:
        return entry
    if not host_runs_x86_64():
        entry.update({"executed": False, "note": NOT_X86})
        return entry
    exe.chmod(0o755)
    entry.update(run_game([], exe, shots, "linux", {"VK_ICD_FILENAMES": icd} if icd else {}))
    return entry


def check_windows(dist: Path, work: Path, shots: Path | None) -> dict:
    archive = find_archive(dist, "windows")
    if archive is None:
        return {"problems": ["no windows archive in dist/"]}
    extract(archive, work / "windows")
    exe = locate(work / "windows", f"{GAME}.exe")
    if exe is None:
        return {"archive": archive.name, "problems": [f"no `{GAME}.exe` in the archive"]}
    fmt, archs = binary_format(exe)
    entry: dict = {"archive": archive.name, "executable": str(exe.relative_to(work / "windows")), "format": fmt, "architectures": archs,
                   "problems": [] if (fmt, archs) == ("pe", ["x86_64"]) else [f"expected a PE x86_64 executable, found {fmt} {archs}"]}
    wine, icd = wine_binary(), lavapipe_icd()
    if entry["problems"]:
        return entry
    if not host_runs_x86_64():
        entry.update({"executed": False, "note": NOT_X86})
        return entry
    if wine is None or shutil.which("xvfb-run") is None:
        entry.update({"executed": False, "note": "Wine or xvfb-run is not installed on this host: the Windows build "
                                                 "was checked by format only, it was not run"})
        return entry
    env = {"WINEDEBUG": "-all", "WINEPREFIX": str(work / "wineprefix"), **({"VK_ICD_FILENAMES": icd} if icd else {})}
    entry.update(run_game(["xvfb-run", "-a", wine], exe, shots, "windows", env))
    entry["note"] = "run under Wine on the Linux host, not on Windows"
    return entry


def check_macos(dist: Path, work: Path) -> dict:
    archives = sorted(p for p in dist.iterdir() if "macos" in p.name.lower() and p.name.lower().endswith((".zip", ".tar.gz", ".tgz")))
    if not archives:
        return {"problems": ["no macos archive in dist/"]}
    entry: dict = {"archives": [a.name for a in archives], "architectures": [], "problems": [], "executed": False,
                   "note": "a macOS program cannot be run on the Linux build host: layout and formats were checked, "
                           "the bundle was not started. It has to be opened once on a Mac to count as verified."}
    for archive in archives:
        target = work / f"macos-{archive.stem}"
        extract(archive, target)
        app = next((p for p in sorted(target.rglob("*.app")) if p.is_dir()), None)
        if app is None:
            entry["problems"].append(f"{archive.name}: no .app bundle")
            continue
        exe = app / "Contents" / "MacOS" / GAME
        if not (app / "Contents" / "Info.plist").is_file():
            entry["problems"].append(f"{archive.name}: {app.name}/Contents/Info.plist is missing")
        if not exe.is_file():
            entry["problems"].append(f"{archive.name}: {app.name}/Contents/MacOS/{GAME} is missing")
            continue
        fmt, archs = binary_format(exe)
        if fmt != "macho":
            entry["problems"].append(f"{archive.name}: the executable is {fmt}, not Mach-O")
        entry["architectures"] += [a for a in archs if a not in entry["architectures"]]
        frameworks = app / "Contents" / "Frameworks"
        for needed in ("libMoltenVK.dylib", "libglfw.3.dylib"):
            lib = frameworks / needed
            if not lib.is_file():
                entry["problems"].append(f"{archive.name}: Contents/Frameworks/{needed} is missing (the program loads it "
                                         "from the bundle; a Mac has no system Vulkan)")
            elif binary_format(lib)[0] != "macho":
                entry["problems"].append(f"{archive.name}: Contents/Frameworks/{needed} is not a Mach-O library")
    for arch in ("arm64", "x86_64"):
        if arch not in entry["architectures"]:
            entry["problems"].append(f"no macOS build for {arch} (Apple Silicon and Intel Macs each need one, or one universal binary)")
    return entry


def verify(dist: Path, shots: Path | None = None) -> dict:
    work = Path(tempfile.mkdtemp(prefix="adw-verify-"))
    try:
        result = {"linux": check_linux(dist, work, shots), "windows": check_windows(dist, work, shots),
                  "macos": check_macos(dist, work)}
    finally:
        shutil.rmtree(work, ignore_errors=True)
    for entry in result.values():
        entry["problems"] = failed(entry)
        entry["passed"] = not entry["problems"]
    result["passed"] = all(result[p]["passed"] for p in ("linux", "windows", "macos"))
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", type=Path)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--shots", type=Path)
    ap.add_argument("--formats", nargs="*", metavar="FILE=FORMAT:ARCH")
    args = ap.parse_args()
    if args.formats is not None:
        ok = True
        for spec in args.formats:
            name, _, want = spec.partition("=")
            fmt, archs = binary_format(name)
            good = f"{fmt}:{archs[0] if archs else ''}" == want
            ok &= good
            print(f"{'ok  ' if good else 'FAIL'} {name}: {fmt} {archs} (expected {want})")
        return 0 if ok else 1
    if args.dist is None or not args.dist.is_dir():
        print(f"no dist directory: {args.dist}")
        return 2
    result = verify(args.dist, args.shots)
    text = json.dumps(result, indent=2, ensure_ascii=False)
    if args.json:
        args.json.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

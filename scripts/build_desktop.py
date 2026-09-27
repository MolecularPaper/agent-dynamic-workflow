"""Build the desktop application as one executable file with PyInstaller.

    uv sync --extra desktop --extra build
    uv run python scripts/build_desktop.py            # dist/adw-desktop (or adw-desktop.exe)

The file contains the Python interpreter, ADW and its dependencies (discord.py, aiohttp, the LLM SDKs)
and, when the ``desktop`` extra is installed, pywebview; the user installs nothing else. PyInstaller
builds for the operating system it runs on, so a Windows file is built on Windows and a macOS file on
macOS (a Linux build opens the system browser unless the GTK or Qt Python bindings exist on the machine).

Options: ``--windowed`` (Windows/macOS: no console window; default when pywebview is importable),
``--console`` (keep the console), ``--name``.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", default="adw-desktop")
    parser.add_argument("--windowed", action="store_true", help="no console window (Windows/macOS)")
    parser.add_argument("--console", action="store_true", help="keep the console window even with pywebview")
    parser.add_argument("--dist", default=str(ROOT / "dist"))
    args = parser.parse_args()

    try:
        import PyInstaller.__main__ as pyinstaller
    except ImportError:
        print("PyInstaller is not installed: uv sync --extra build", file=sys.stderr)
        return 2

    has_webview = importlib.util.find_spec("webview") is not None
    windowed = (args.windowed or has_webview) and not args.console and sys.platform in ("win32", "darwin")
    cmd = [
        str(ROOT / "scripts/adw_desktop_entry.py"),
        "--name", args.name, "--onefile", "--noconfirm", "--clean",
        "--paths", str(ROOT / "src"),
        "--distpath", args.dist,
        "--workpath", str(ROOT / "build/pyinstaller"),
        "--specpath", str(ROOT / "build/pyinstaller"),
        # every ADW module (providers and handlers are imported lazily) and every packaged data file
        # (resources/*.yaml, dashboard.html, agents/prompts/*.md)
        "--collect-submodules", "adw",
        "--collect-data", "adw",
        "--exclude-module", "tkinter",
    ]
    if has_webview:
        cmd += ["--collect-all", "webview"]
    if windowed:
        cmd.append("--windowed")
    print("pyinstaller", " ".join(cmd), flush=True)
    pyinstaller.run(cmd)
    suffix = ".exe" if sys.platform == "win32" else ""
    print(f"built {Path(args.dist) / (args.name + suffix)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

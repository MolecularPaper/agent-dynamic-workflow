"""Build the desktop application as one executable file with PyInstaller.

    uv sync --extra desktop --extra build --extra claude-code
    uv run python scripts/build_desktop.py            # dist/adw-desktop (or adw-desktop.exe)

The file contains the Python interpreter, ADW and its dependencies (discord.py, aiohttp, the LLM SDKs)
and, when the ``desktop`` extra is installed, pywebview; the user installs nothing else. PyInstaller
builds for the operating system it runs on, so a Windows file is built on Windows and a macOS file on
macOS (a Linux build opens the system browser unless the GTK or Qt Python bindings exist on the machine).

Optional providers are frozen only when their package is installed in the build environment: the
``claude_code`` provider needs ``claude-agent-sdk`` (the ``claude-code`` extra) and the Gemini provider
``google-genai`` (the ``gemini`` extra). Without the package the executable refuses that provider kind when
the runtime starts, so the script prints which ones it leaves out, and ``--require <module>`` turns the
note into a failure (the release workflow requires ``claude_agent_sdk``). The SDK's own copy of the
``claude`` CLI (``claude_agent_sdk/_bundled``, about 230 MB) is not packaged: the provider runs the
``claude`` CLI installed on the machine, exactly like a source installation.

Options: ``--windowed`` (Windows/macOS: no console window; default when pywebview is importable),
``--console`` (keep the console), ``--name``, ``--require``.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Optional provider packages: import name, the extra that installs it, what the executable loses without it.
OPTIONAL = (
    ("claude_agent_sdk", "claude-code", "models.providers.<name>.kind: claude_code (Claude Code login)"),
    ("google.genai", "gemini", "models.providers.<name>.kind: gemini"),
)

FindSpec = Callable[[str], object | None]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", default="adw-desktop")
    parser.add_argument("--windowed", action="store_true", help="no console window (Windows/macOS)")
    parser.add_argument("--console", action="store_true", help="keep the console window even with pywebview")
    parser.add_argument("--dist", default=str(ROOT / "dist"))
    parser.add_argument("--require", action="append", default=[], metavar="MODULE",
                        help="fail when this optional module is not installed (e.g. claude_agent_sdk)")
    return parser.parse_args(argv)


def plan(args: argparse.Namespace, *, platform: str = sys.platform,
         find_spec: FindSpec = importlib.util.find_spec) -> tuple[list[str], list[str], list[str]]:
    """The PyInstaller command line, the notes about optional packages the executable will not contain, and
    the required modules among them (``--require``) that are missing."""

    def installed(module: str) -> bool:
        try:
            return find_spec(module) is not None
        except (ImportError, ValueError):  # a dotted name whose parent package is not installed
            return False

    has_webview = installed("webview")
    windowed = (args.windowed or has_webview) and not args.console and platform in ("win32", "darwin")
    cmd = [
        str(ROOT / "scripts/adw_desktop_entry.py"),
        "--name", args.name, "--onefile", "--noconfirm", "--clean",
        "--paths", str(ROOT / "src"),
        "--distpath", args.dist,
        "--workpath", str(ROOT / "build/pyinstaller"),
        "--specpath", str(ROOT / "build/pyinstaller"),
        # every ADW module (providers and handlers are imported lazily) and every packaged data file
        # (resources/*.yaml, dashboard.html, agents/prompts/*.md). Optional SDKs are picked up through these
        # imports as plain modules; nothing collects their data directories (claude_agent_sdk/_bundled).
        "--collect-submodules", "adw",
        "--collect-data", "adw",
        "--exclude-module", "tkinter",
    ]
    if has_webview:
        cmd += ["--collect-all", "webview"]
    if windowed:
        cmd.append("--windowed")
    notes, missing = [], []
    for module, extra, feature in OPTIONAL:
        if installed(module):
            continue
        notes.append(f"note: {module} is not installed, so the executable will not support {feature}; "
                     f"install the '{extra}' extra (uv sync --extra {extra}) to include it")
        if module in args.require:
            missing.append(module)
    for module in args.require:
        if module not in {m for m, _, _ in OPTIONAL} and not installed(module):
            missing.append(module)
    return cmd, notes, missing


def main(argv: list[str] | None = None, *, find_spec: FindSpec = importlib.util.find_spec) -> int:
    args = parse_args(argv)
    cmd, notes, missing = plan(args, find_spec=find_spec)
    for note in notes:
        print(note, file=sys.stderr, flush=True)
    if missing:
        print(f"required module(s) not installed: {', '.join(missing)} (--require)", file=sys.stderr)
        return 2

    try:
        import PyInstaller.__main__ as pyinstaller
    except ImportError:
        print("PyInstaller is not installed: uv sync --extra build", file=sys.stderr)
        return 2

    print("pyinstaller", " ".join(cmd), flush=True)
    pyinstaller.run(cmd)
    suffix = ".exe" if sys.platform == "win32" else ""
    print(f"built {Path(args.dist) / (args.name + suffix)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

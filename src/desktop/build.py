"""Build the desktop application as one executable file with PyInstaller.

    uv sync --extra desktop --extra build --extra claude-code
    uv run python -m src.desktop.build                # dist/adw-desktop (or adw-desktop.exe)
    uv sync --extra desktop --extra build --extra claude-code --extra debug
    uv run python -m src.desktop.build --build-type Debug

The file contains the Python interpreter, ADW and its dependencies (discord.py, aiohttp, the LLM SDKs)
and, when the ``desktop`` extra is installed, pywebview; the user installs nothing else. PyInstaller
builds for the operating system it runs on, so a Windows file is built on Windows and a macOS file on
macOS (a Linux build opens the system browser unless the GTK or Qt Python bindings exist on the machine).

Build types (``--build-type``):

- ``Release`` (default) is the file for users. Its bytecode is optimized (``python -O``: no ``assert`` statements
  and no ``if __debug__:`` blocks) and it contains no debugger.
- ``Debug`` is the file for finding a defect. Its bytecode is not optimized, it keeps the console window, and it
  contains debugpy: ``adw-desktop --debug-port <port>`` lets a debugger attach (``src/desktop/debugger.py``).

Optional providers are frozen only when their package is installed in the build environment: the
``claude_code`` provider needs ``claude-agent-sdk`` (the ``claude-code`` extra) and the Gemini provider
``google-genai`` (the ``gemini`` extra). Without the package the executable cannot run that provider kind
(``claude_code``: the runtime refuses to start; ``gemini``: the provider factory skips it with a warning and
the model router never routes to it), so the script prints which ones it leaves out, and ``--require <module>``
turns the note into a failure (the release workflow requires ``claude_agent_sdk``). The SDK's own copy of the
``claude`` CLI (``claude_agent_sdk/_bundled``, about 230 MB) is not packaged: the provider runs the
``claude`` CLI installed on the machine, exactly like a source installation.

Options: ``--build-type``, ``--windowed`` (Windows/macOS: no console window; default of a Release build when
pywebview is importable), ``--console`` (keep the console), ``--name``, ``--require``.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

# The same table the desktop status reports (`optional_sdks`), so the release smoke test checks exactly what
# this module collected.
from src.llm.optional import OPTIONAL_SDKS, FindSpec, installed

# the checkout this module belongs to (src/desktop/build.py): PyInstaller finds the package in it and the build
# and dist directories are created in it
_ROOT = Path(__file__).resolve().parents[2]
# the import package the executable is built from (the directory `src` of the checkout)
_PACKAGE = "src"
# the script PyInstaller starts the executable from: the package's own `python -m src.desktop` entry
_ENTRY_SCRIPT = Path(__file__).with_name("__main__.py")
# modules left out of the executable. PyInstaller is a build-time dependency that only this module's `main`
# imports; the exclusion keeps `--collect-submodules`, which collects this module too, from freezing it.
_EXCLUDED_MODULES = ("tkinter", "PyInstaller")

RELEASE = "Release"
DEBUG = "Debug"
BUILD_TYPES = (RELEASE, DEBUG)
# PyInstaller's --optimize. Level 2 would also remove the docstrings, which a dependency may read at runtime.
_OPTIMIZE_LEVEL = {RELEASE: "1", DEBUG: "0"}
_DEBUGGER = "debugpy"
# left out of a Release executable: the debugger and the only module that imports it
_DEBUG_ONLY_MODULES = (_DEBUGGER, f"{_PACKAGE}.desktop.debugger")
# Standard library modules the debugger imports. PyInstaller does not find them itself: debugpy loads its own copy
# of pydevd from data files, whose imports are not analysed.
_DEBUGGER_IMPORTS = ("code", "trace", "xml.dom.minidom", "xmlrpc.server")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", default="adw-desktop")
    parser.add_argument("--build-type", choices=BUILD_TYPES, default=RELEASE,
                        help="Release: optimized, for users (default); Debug: with a debugger and a console window")
    parser.add_argument("--windowed", action="store_true", help="no console window (Windows/macOS)")
    parser.add_argument("--console", action="store_true", help="keep the console window even with pywebview")
    parser.add_argument("--dist", default=str(_ROOT / "dist"))
    parser.add_argument("--require", action="append", default=[], metavar="MODULE",
                        help="fail when this optional module is not installed (e.g. claude_agent_sdk)")
    return parser.parse_args(argv)


def plan(args: argparse.Namespace, *, platform: str = sys.platform,
         find_spec: FindSpec = importlib.util.find_spec) -> tuple[list[str], list[str], list[str]]:
    """The PyInstaller command line, the notes about optional packages the executable will not contain, and
    the required modules (``--require``, and the debugger of a Debug build) that are missing."""
    debug = args.build_type == DEBUG
    has_webview = installed("webview", find_spec)
    windowed = ((args.windowed or (has_webview and not debug)) and not args.console
                and platform in ("win32", "darwin"))
    cmd = [
        str(_ENTRY_SCRIPT),
        "--name", args.name, "--onefile", "--noconfirm", "--clean",
        "--paths", str(_ROOT),
        "--distpath", args.dist,
        "--workpath", str(_ROOT / "build/pyinstaller"),
        "--specpath", str(_ROOT / "build/pyinstaller"),
        # every ADW module (providers and handlers are imported lazily) and every packaged data file
        # (resources/*.yaml, dashboard.html, agents/prompts/*.md, locales/*.json)
        "--collect-submodules", _PACKAGE,
        "--collect-data", _PACKAGE,
        "--optimize", _OPTIMIZE_LEVEL[args.build_type],
    ]
    for module in _EXCLUDED_MODULES if debug else _EXCLUDED_MODULES + _DEBUG_ONLY_MODULES:
        cmd += ["--exclude-module", module]
    if debug:
        cmd += ["--collect-all", _DEBUGGER]
        for module in _DEBUGGER_IMPORTS:
            cmd += ["--hidden-import", module]
    if has_webview:
        cmd += ["--collect-all", "webview"]
    required = [*args.require, _DEBUGGER] if debug else args.require
    notes, missing = [], []
    for module, extra, kind in OPTIONAL_SDKS:
        if installed(module, find_spec):
            # modules only: the SDK's data directory (claude_agent_sdk/_bundled, a 230 MB copy of the claude
            # CLI) stays out; the provider runs the CLI installed on the machine
            cmd += ["--collect-submodules", module]
            continue
        notes.append(f"note: {module} is not installed, so the executable will not support "
                     f"models.providers.<name>.kind: {kind}; install the '{extra}' extra "
                     f"(uv sync --extra {extra}) to include it")
        if module in required:
            missing.append(module)
    for module in required:
        if module not in {m for m, _, _ in OPTIONAL_SDKS} and not installed(module, find_spec):
            missing.append(module)
    if windowed:
        cmd.append("--windowed")
    return cmd, notes, missing


def main(argv: list[str] | None = None, *, find_spec: FindSpec = importlib.util.find_spec) -> int:
    args = parse_args(argv)
    cmd, notes, missing = plan(args, find_spec=find_spec)
    for note in notes:
        print(note, file=sys.stderr, flush=True)
    if missing:
        print(f"required module(s) not installed: {', '.join(missing)}", file=sys.stderr)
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

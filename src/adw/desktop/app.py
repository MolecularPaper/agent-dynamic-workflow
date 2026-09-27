"""Desktop entry point: one process serves the dashboard on the loopback address and shows it in a
native window (pywebview, when installed) or in the system browser.

``adw desktop`` / ``adw-desktop`` / the PyInstaller executable all end up here. The asyncio loop (HTTP
server, Discord client, agents) runs in a background thread because the GUI toolkit needs the main
thread; closing the window stops the runtime and the server.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import threading
import webbrowser
from pathlib import Path

from adw.config import SetupError
from adw.desktop.controller import AppController
from adw.project import init_project

DEFAULT_PORT = 8765
TITLE = "ADW 관리자 대시보드"


def _webview():
    """The pywebview module when a window can be shown here: the optional extra is installed and a GUI
    back end exists (WebView2 on Windows, WebKit on macOS, GTK or Qt bindings on Linux)."""
    try:
        import webview  # optional extra `desktop`

        logging.getLogger("pywebview").setLevel(logging.CRITICAL)  # the probe below logs tracebacks otherwise
        webview.initialize()  # pyright: ignore[reportPrivateImportUsage] - raises without a usable back end
    except Exception:  # noqa: BLE001
        return None
    return webview


def build_server(controller: AppController, port: int):
    from adw.dashboard.server import DashboardServer

    # The remembered (or --project) project is known before any runtime exists: settings and secrets must
    # open right away, e.g. to enter the key a failed auto-start is missing.
    server = DashboardServer(None, host="127.0.0.1", port=port, live=False, controller=controller,
                             project_root=controller.project)
    controller.server = server
    return server


async def start_all(controller: AppController, port: int) -> str:
    """Start the HTTP server (falling back to a free port when the configured one is taken) and, when a
    project is remembered, the runtime."""
    server = build_server(controller, port)
    try:
        url = await server.start()
    except SetupError:
        if port == 0:
            raise
        server = build_server(controller, 0)
        url = await server.start()
    controller.secrets.export()
    if controller.project is not None:
        controller.created = init_project(controller.project)  # a `--project` given on the command line
        if controller.auto_start:
            await controller.start_runtime()
    return url


async def _serve_in_browser(controller: AppController, port: int, open_browser: bool) -> None:
    url = await start_all(controller, port)
    print(f"ADW dashboard at {url} (Ctrl+C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        await asyncio.Event().wait()
    finally:
        await controller.shutdown()
        await controller.server.stop()


def _run_with_window(webview, controller: AppController, port: int) -> int:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="adw-loop", daemon=True)
    thread.start()
    try:
        url = asyncio.run_coroutine_threadsafe(start_all(controller, port), loop).result(timeout=60)
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        loop.call_soon_threadsafe(loop.stop)
        return 1
    window = webview.create_window(TITLE, url, width=1360, height=900, min_size=(900, 600))
    controller.window = window
    webview.start()  # blocks until the window is closed
    controller.window = None
    try:
        asyncio.run_coroutine_threadsafe(controller.shutdown(), loop).result(timeout=30)
        asyncio.run_coroutine_threadsafe(controller.server.stop(), loop).result(timeout=10)
    except Exception as exc:  # noqa: BLE001
        print(f"shutdown: {exc}", file=sys.stderr)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="adw-desktop", description="ADW dashboard as a desktop application")
    parser.add_argument("--project", type=Path, help="git repository to open (default: the last one used)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"loopback port (default {DEFAULT_PORT}; 0 = any free port)")
    parser.add_argument("--browser", action="store_true", help="open the system browser instead of a window")
    parser.add_argument("--no-open", action="store_true", help="print the URL only (with --browser)")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    controller = AppController()
    controller.load_state()
    controller.secrets.export()  # saved keys are in effect (and shown as set) before any runtime starts
    if args.project is not None:
        root = args.project.expanduser().resolve()
        if not (root / ".git").exists():
            print(f"error: {root} is not a git repository root", file=sys.stderr)
            return 2
        controller.project = root
    webview = None if args.browser else _webview()
    if webview is None:
        try:
            asyncio.run(_serve_in_browser(controller, args.port, open_browser=not args.no_open))
        except KeyboardInterrupt:
            pass
        except SetupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0
    return _run_with_window(webview, controller, args.port)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

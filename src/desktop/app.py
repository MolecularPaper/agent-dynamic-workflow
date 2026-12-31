"""Desktop entry point: one process serves the dashboard on the loopback address and shows it in a
native window (pywebview, when installed) or in the system browser.

``adw-desktop``, ``python -m src.desktop`` and the PyInstaller executable all end up here. The asyncio loop (HTTP
server, Discord client, agents) runs in a background thread because the GUI toolkit needs the main
thread; closing the window stops the runtime and the server.

An update of the program (``src/desktop/updater.py``) starts this entry point a second time with ``--handover``:
the new process takes the port, the project and the runs of the one that started it, which then closes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import threading
import webbrowser
from pathlib import Path

from src.build_info import recorded
from src.config import DASHBOARD_PORT
from src.desktop.console import hide_child_consoles
from src.desktop.controller import WINDOW_TITLE, AppController
from src.desktop.handover import BUILD_INFO_OPTION, HANDOVER_OPTION, PORT_OPTION, Ticket, signal_ready
from src.desktop.updater import build_label
from src.errors import SetupError
from src.i18n import t
from src.logging_setup import configure_stderr
from src.project import init_project, is_git_root

_WINDOW_SIZE = (1360, 900)  # width and height of the window when it opens, in pixels
_WINDOW_MIN_SIZE = (900, 600)
_START_TIMEOUT = 60  # seconds the server and the controller may take to start
_SHUTDOWN_TIMEOUT = 30  # seconds the controller may take to stop the runtime after the window closes
_SERVER_STOP_TIMEOUT = 10  # seconds the dashboard server may take to stop
_LOOP_JOIN_TIMEOUT = 5  # seconds waited for the event loop's thread to end
_MAX_PORT = 65535
_TAKEOVER_TIMEOUT = 15  # seconds the port of the process this one replaces may take to become free
_TAKEOVER_PAUSE = 0.02  # seconds between two attempts to listen on it
_STDOUT = "-"  # value of --build-info: print the record instead of writing a file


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


def _build_server(controller: AppController, port: int):
    from src.dashboard.server import DashboardServer

    # The remembered (or --project) project is known before any runtime exists: settings and secrets must
    # open right away, e.g. to enter the key a failed auto-start is missing.
    server = DashboardServer(None, port=port, live=False, controller=controller,
                             project_root=controller.project)
    controller.server = server
    return server


async def _take_over(server, ticket: Ticket) -> str | None:
    """Tell the process this one replaces that this one is ready, then listen on its port as soon as it is
    free. None when the port did not become free in time."""
    await signal_ready(ticket)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _TAKEOVER_TIMEOUT
    while True:
        try:
            return await server.start()
        except SetupError:
            if loop.time() >= deadline:
                return None
            await asyncio.sleep(_TAKEOVER_PAUSE)


async def start_all(controller: AppController, port: int, ticket: Ticket | None = None) -> str:
    """Start the HTTP server (falling back to a free port when the configured one is taken) and, when a
    project is remembered, the runtime. With ``ticket`` this process replaces a running one: it takes that
    process's port and starts the runtime that one ran, resuming its runs."""
    server = _build_server(controller, port)
    url = None
    try:
        url = await _take_over(server, ticket) if ticket is not None else await server.start()
    except SetupError:
        if port == 0 or ticket is not None:  # a handover the running program refused ends this process
            raise
    if url is None:
        server = _build_server(controller, 0)
        url = await server.start()
    controller.export_secrets()
    controller.updater.start()
    if controller.project is not None:
        controller.created = init_project(controller.project)  # a `--project` given on the command line
        if ticket is None:
            if controller.auto_start:
                await controller.start_runtime()
        elif ticket.mode is not None:
            await controller.start_runtime(ticket.mode, resume=ticket.runs)
            if ticket.announce:  # the replaced process told the messenger that the update started
                build = controller.updater.build
                label = build_label(build.version, build.number) if build is not None else ""
                controller.announce_once_started(t("update.notices.finished", build=label))
    return url


def _stop_on_sigterm(stop: asyncio.Event) -> None:
    """End the browser mode on SIGTERM as on Ctrl+C: a process supervisor stops the program with that signal, and
    the runtime must still be stopped (which synchronises the ledger mirror once more) and the state saved. An
    event loop without signal handlers (Windows) keeps the default: the process ends at once."""
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    except (NotImplementedError, RuntimeError):  # no handlers on this loop, or not the main thread
        pass


async def _serve_in_browser(controller: AppController, port: int, open_browser: bool,
                            ticket: Ticket | None = None) -> None:
    stop = asyncio.Event()
    controller.quit = stop.set  # called on this loop (an update that handed the program over)
    url = await start_all(controller, port, ticket)
    if ticket is None:
        print(f"ADW dashboard at {url} (Ctrl+C to stop)", flush=True)
    else:  # the terminal that started the replaced process no longer stops this one
        print(f"ADW dashboard at {url} (updated; stop process {os.getpid()} to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    _stop_on_sigterm(stop)
    try:
        await stop.wait()
    finally:
        await controller.shutdown()
        await controller.server.stop()


def _run_with_window(webview, controller: AppController, port: int, ticket: Ticket | None = None) -> int:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="adw-loop", daemon=True)
    thread.start()
    try:
        url = asyncio.run_coroutine_threadsafe(start_all(controller, port, ticket), loop).result(timeout=_START_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        loop.call_soon_threadsafe(loop.stop)
        return 1
    window = webview.create_window(t(WINDOW_TITLE), url, width=_WINDOW_SIZE[0], height=_WINDOW_SIZE[1], min_size=_WINDOW_MIN_SIZE)
    controller.window = window
    # the toolkit closes the window on its own thread: an update that handed the program over does not wait for it
    controller.quit = lambda: threading.Thread(target=window.destroy, name="adw-quit", daemon=True).start()
    webview.start()  # blocks until the window is closed
    controller.window = None
    try:
        asyncio.run_coroutine_threadsafe(controller.shutdown(), loop).result(timeout=_SHUTDOWN_TIMEOUT)
        asyncio.run_coroutine_threadsafe(controller.server.stop(), loop).result(timeout=_SERVER_STOP_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        print(f"shutdown: {exc}", file=sys.stderr)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=_LOOP_JOIN_TIMEOUT)
    return 0


def _port(text: str) -> int:
    """The value of ``--port``: argparse reports anything but 0 to 65535 as a usage error, before a socket is
    asked for it."""
    try:
        port = int(text)
    except ValueError:
        port = -1
    if not 0 <= port <= _MAX_PORT:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number (0 to {_MAX_PORT}; 0 = any free port)")
    return port


def _start_debugger(port: int) -> bool:
    """Accept a debugger client on ``port``; False (with the reason on stderr) when that is not possible."""
    from src.desktop import debugger  # absent from a Release executable

    try:
        listening = debugger.listen(port)
    except debugger.DebuggerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return False
    print(f"debugger listening on {debugger.HOST}:{listening}", flush=True)
    if not debugger.sources_found():
        print("warning: breakpoints do not stop the program: start it in the root of the checkout it was built from",
              file=sys.stderr)
    return True


def _print_build_info(destination: str) -> int:
    """Write which build this program is (``BuildInfo`` as JSON; ``null`` for a program run from the sources) to
    the file ``destination``, or to the standard output. An executable without a console has no standard output:
    the update of the program asks for a file."""
    build = recorded()
    text = json.dumps(build.as_dict() if build is not None else None)
    if destination == _STDOUT:
        print(text)
    else:
        Path(destination).write_text(text, encoding="utf-8")
    return 0


def _launch_options(args: argparse.Namespace, *, windowed: bool) -> list[str]:
    """The options a process that replaces this one is started with (the port and the ticket are added to
    them). A program without a window opens no second browser tab: the page that is open follows it."""
    options = [] if windowed else ["--browser", "--no-open"]
    return [*options, "--verbose"] if args.verbose else options


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="adw-desktop", description="ADW dashboard as a desktop application")
    parser.add_argument("--project", type=Path, help="git repository to open (default: the last one used)")
    parser.add_argument(PORT_OPTION, type=_port, default=DASHBOARD_PORT,
                        help=f"loopback port (default {DASHBOARD_PORT}; 0 = any free port)")
    parser.add_argument("--browser", action="store_true", help="open the system browser instead of a window")
    parser.add_argument("--no-open", action="store_true", help="print the URL only (with --browser)")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument(BUILD_INFO_OPTION, nargs="?", const=_STDOUT, metavar="FILE",
                        help="print which build this program is (or write it to FILE) and exit")
    # set by the program itself when an update starts its new file (src/desktop/handover.py)
    parser.add_argument(HANDOVER_OPTION, type=Path, help=argparse.SUPPRESS)
    if __debug__:  # a Release executable has no debugger (src/desktop/build.py)
        parser.add_argument("--debug-port", type=_port, metavar="PORT",
                            help="loopback port a debugger (e.g. VS Code) attaches to (0 = any free port)")
    args = parser.parse_args(argv)
    if args.build_info is not None:
        return _print_build_info(args.build_info)
    if __debug__:
        if args.debug_port is not None and not _start_debugger(args.debug_port):
            return 2
    configure_stderr(args.verbose)
    hide_child_consoles()  # Windows: git, the claude CLI and a Worker's commands open no console window
    ticket = None
    if args.handover is not None:
        try:
            ticket = Ticket.take(args.handover)
        except SetupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    controller = AppController()
    controller.load_state()
    controller.export_secrets()  # saved keys are in effect (and shown as set) before any runtime starts
    if args.project is not None:
        root = args.project.expanduser().resolve()
        if not is_git_root(root):
            print(f"error: {root} is not a git repository root", file=sys.stderr)
            return 2
        controller.project = root
    webview = None if args.browser else _webview()
    controller.launch_options = _launch_options(args, windowed=webview is not None)
    if webview is None:
        try:
            asyncio.run(_serve_in_browser(controller, args.port, open_browser=not args.no_open, ticket=ticket))
        except KeyboardInterrupt:
            pass
        except SetupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0
    return _run_with_window(webview, controller, args.port, ticket)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

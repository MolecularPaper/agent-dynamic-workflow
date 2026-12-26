"""The debugger of the desktop program: a client of the Debug Adapter Protocol (VS Code, for example) attaches to
the running process, stops it at breakpoints and reads its variables (debugpy, the ``debug`` extra).

A source checkout and a Debug executable have it. A Release executable does not: ``app.py`` offers the option
under ``__debug__`` only, and ``build.py`` leaves this module and debugpy out.
"""

from __future__ import annotations

import socket
from pathlib import Path

# a debugger client runs any code in this process, so only this computer may connect
HOST = "127.0.0.1"


class DebuggerError(RuntimeError):
    """The debugger cannot be started; the message is shown on the console."""


def listen(port: int) -> int:
    """Accept a debugger client on ``port`` (0 = any free port) and return the port. The program goes on without
    waiting for a client."""
    try:
        import debugpy  # optional extra `debug`
    except ImportError as exc:
        raise DebuggerError("debugpy is not installed: uv sync --extra debug") from exc
    try:
        socket.create_server((HOST, port)).close()  # debugpy waits forever when it cannot bind the port
    except OSError as exc:
        raise DebuggerError(f"the debugger cannot listen on {HOST}:{port}: {exc.strerror}") from exc
    # git, the CLIs and a Worker's commands run without the debugger
    debugpy.configure(subProcess=False)
    # The adapter is a second Python process by default, started with `sys.executable`: in an executable that is
    # this program itself.
    return debugpy.listen((HOST, port), in_process_debug_adapter=True)[1]


def sources_found() -> bool:
    """Whether the debugger finds the source files of this program, which it needs to stop at a breakpoint. The
    code in an executable names its files relative to the checkout it was built from (``src/desktop/debugger.py``),
    so the executable must be started in the root of that checkout."""
    return Path(listen.__code__.co_filename).is_file()

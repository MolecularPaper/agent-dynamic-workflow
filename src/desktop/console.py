"""Windows: the programs this process starts open no console window.

The Windows executable is built without a console (``--windowed``, ``src/desktop/build.py``). A console
program started by a process that has no console gets a console window of its own, which closes when the
program ends, unless it is created with ``CREATE_NO_WINDOW``
(https://docs.python.org/3/library/subprocess.html#subprocess-hide-window). ADW starts such programs all the
time: ``git`` for every commit and merge, the ``claude``, ``codex`` or ``agy`` CLI for every turn of a
``claude_code``, ``codex`` or ``antigravity`` agent, ``docker`` and the commands of a Worker.

The flag is made the default of ``subprocess.Popen`` instead of being passed by each caller: the Claude Agent
SDK starts the CLI itself (``anyio.open_process``) and takes no creation flags from its caller. asyncio and
anyio create their processes with ``subprocess.Popen`` too (``asyncio.windows_utils.Popen`` is a subclass), so
the one default reaches every caller.
"""

from __future__ import annotations

import functools
import inspect
import subprocess
import sys
from typing import Any

_WINDOWS = "win32"  # ``sys.platform`` on Windows
# The process creation flag of the Windows API that runs a console program without a console window; a program
# that is not a console program ignores it. ``subprocess`` defines the name on Windows only.
# https://learn.microsoft.com/en-us/windows/win32/procthread/process-creation-flags
CREATE_NO_WINDOW = 0x08000000
_FLAGS = "creationflags"  # the parameter of ``subprocess.Popen`` that takes the creation flags
_INSTALLED = "_adw_hides_child_consoles"  # set on the replaced initializer: a second call changes nothing


def hide_child_consoles(popen: type = subprocess.Popen, platform: str = sys.platform) -> None:
    """Add ``CREATE_NO_WINDOW`` to the creation flags of every process ``popen`` and its subclasses start.
    The flags a caller passes are kept. Does nothing on other platforms than Windows."""
    start = popen.__init__
    if platform != _WINDOWS or getattr(start, _INSTALLED, False):
        return
    signature = inspect.signature(start)

    @functools.wraps(start)
    def start_without_window(*args: Any, **kwargs: Any) -> None:
        call = signature.bind(*args, **kwargs)
        call.arguments[_FLAGS] = call.arguments.get(_FLAGS, 0) | CREATE_NO_WINDOW
        start(*call.args, **call.kwargs)

    setattr(start_without_window, _INSTALLED, True)
    popen.__init__ = start_without_window

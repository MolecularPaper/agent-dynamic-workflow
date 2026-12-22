"""The programs the desktop program starts open no console window on Windows (``src/desktop/console.py``)."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from src.desktop import app
from src.desktop.console import CREATE_NO_WINDOW, hide_child_consoles

_WINDOWS = "win32"
_NEW_PROCESS_GROUP = 0x00000200  # CREATE_NEW_PROCESS_GROUP: a creation flag a caller passes for its own purpose
_COMMAND = [sys.executable, "-c", "pass"]
# Prints 1 when this process has a console window that is shown, 0 otherwise.
_WINDOW_PROBE = ("import ctypes; window = ctypes.windll.kernel32.GetConsoleWindow(); "
                 "print(int(bool(window) and bool(ctypes.windll.user32.IsWindowVisible(window))))")


def _process_class() -> tuple[type, list[int]]:
    """A stand-in for ``subprocess.Popen`` that starts nothing, and the creation flags of every start it was
    asked for."""
    started: list[int] = []

    class Process:
        def __init__(self, args: list[str], stdin: int | None = None, creationflags: int = 0, **kwargs: object):
            started.append(creationflags)

    return Process, started


def test_a_process_started_on_windows_gets_the_no_window_flag_and_keeps_the_flags_of_its_caller():
    """The Windows executable has no console, so every ``git``, ``claude`` and ``docker`` it started opened a
    console window that closed again when the command ended."""
    process, started = _process_class()
    hide_child_consoles(process, _WINDOWS)

    process(_COMMAND)
    process(_COMMAND, creationflags=_NEW_PROCESS_GROUP)
    process(_COMMAND, None, _NEW_PROCESS_GROUP)  # the flags passed by position

    assert started == [CREATE_NO_WINDOW, _NEW_PROCESS_GROUP | CREATE_NO_WINDOW, _NEW_PROCESS_GROUP | CREATE_NO_WINDOW]


def test_a_subclass_that_calls_the_initializer_of_its_base_gets_the_flag():
    """asyncio starts its processes with a subclass of ``subprocess.Popen`` (``asyncio.windows_utils.Popen``), and
    anyio and the Claude Agent SDK start theirs with asyncio: the default has to reach them without their help."""
    process, started = _process_class()

    class Forwarding(process):  # defined before the default is installed, as asyncio's class is
        def __init__(self, args: list[str], **kwargs: object):
            super().__init__(args, **kwargs)

    hide_child_consoles(process, _WINDOWS)
    Forwarding(_COMMAND, stdin=subprocess.PIPE)

    assert started == [CREATE_NO_WINDOW]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_other_platforms_start_processes_as_before(platform):
    process, started = _process_class()
    initializer = process.__init__

    hide_child_consoles(process, platform)
    process(_COMMAND)

    assert process.__init__ is initializer
    assert started == [0]


def test_a_second_call_changes_nothing():
    process, started = _process_class()
    hide_child_consoles(process, _WINDOWS)
    initializer = process.__init__

    hide_child_consoles(process, _WINDOWS)
    process(_COMMAND)

    assert process.__init__ is initializer
    assert started == [CREATE_NO_WINDOW]


def test_the_flag_reaches_the_initializer_of_subprocess_popen():
    """The parameter is found by its name in the signature of ``subprocess.Popen``. On other platforms than
    Windows that initializer refuses any creation flag, which shows that it received one."""

    class Process(subprocess.Popen):  # the default is installed on this class only
        pass

    hide_child_consoles(Process, _WINDOWS)

    if sys.platform == _WINDOWS:
        assert Process(_COMMAND).wait() == 0
    else:
        with pytest.raises(ValueError, match="creationflags is only supported on Windows"):
            Process(_COMMAND)


def test_the_default_is_installed_on_subprocess_popen_on_windows_only(monkeypatch):
    initializer = subprocess.Popen.__init__
    monkeypatch.setattr(subprocess.Popen, "__init__", initializer)  # put back after the test

    hide_child_consoles()

    assert (subprocess.Popen.__init__ is not initializer) == (sys.platform == _WINDOWS)


def test_the_program_installs_the_default_when_it_starts(tmp_path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(app, "configure_stderr", lambda verbose: None)  # the log handlers of the test run stay
    monkeypatch.setattr(app, "hide_child_consoles", lambda: calls.append("hidden"))

    assert app.main(["--project", str(tmp_path)]) == 2  # not a git repository: the program ends before it serves
    assert calls == ["hidden"]


@pytest.mark.skipif(sys.platform != _WINDOWS, reason="console windows exist on Windows only")
async def test_a_child_process_shows_no_console_window(monkeypatch):
    """What the flag is for, asked of the child itself: started with ``subprocess`` and with asyncio, it has no
    console window that is shown."""
    monkeypatch.setattr(subprocess.Popen, "__init__", subprocess.Popen.__init__)  # put back after the test
    hide_child_consoles()
    probe = [sys.executable, "-c", _WINDOW_PROBE]

    assert subprocess.run(probe, capture_output=True, text=True, check=True).stdout.strip() == "0"
    child = await asyncio.create_subprocess_exec(*probe, stdout=asyncio.subprocess.PIPE)
    output, _ = await child.communicate()
    assert output.decode().strip() == "0"

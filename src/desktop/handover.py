"""Handing the program over to a newer file of itself while the dashboard stays open.

The running process (the old one) puts the new file in the place of its own executable, keeps the file it runs
from beside it, and starts the new file with a ticket: a private file that names the port to take over, the runs
to resume and a value only the two processes know. The new process sends that value to the old one once it is
ready to serve; the old one then closes its server and ends, and the new one listens on the same port. When the
new process never becomes ready the old one puts its own file back.

A running executable can be renamed on every supported system but not overwritten (Windows locks the file, macOS
ends a program whose signed file changed), so both the exchange and its reversal are renames inside one folder.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

import aiohttp

from src.build_info import BuildInfo, parse
from src.config import DASHBOARD_HOST
from src.errors import SetupError, UpdateError
from src.i18n import t

READY_PATH = "/api/app/update/ready"  # where the new process tells the old one that it is ready
BUILD_INFO_OPTION = "--build-info"  # options of the program (src/desktop/app.py) this module starts it with
HANDOVER_OPTION = "--handover"
PORT_OPTION = "--port"
KEPT_SUFFIX = ".old"  # the file the program ran from before the last update, kept beside the executable
_STAGED_SUFFIX = ".new"  # the new file, beside the executable, until the exchange
_TICKET_PREFIX = "handover-"
_PROBE_FILE = "build-info.json"
_PROBE_TIMEOUT = 120  # seconds a new file may take to say which build it is (a one-file executable unpacks first)
_READY_TIMEOUT = aiohttp.ClientTimeout(total=15)
_RESTORE_ATTEMPTS = 20  # Windows releases the file of a process a moment after the process ended
_RESTORE_PAUSE = 0.25  # seconds between two attempts
_PRIVATE = 0o600
_EXECUTABLE_MODE = 0o755
# PyInstaller: a program that starts its own executable as a separate instance sets this variable
# (https://pyinstaller.org/en/stable/common-issues-and-pitfalls.html), and gives a program outside the bundle the
# library path the bundle replaced (https://pyinstaller.org/en/stable/runtime-information.html).
_RESET_ENVIRONMENT = "PYINSTALLER_RESET_ENVIRONMENT"
_LIBRARY_PATHS = ("LD_LIBRARY_PATH", "LIBPATH")
_ORIGINAL_SUFFIX = "_ORIG"
_TASKKILL = "taskkill"  # Windows: ends a process and, with /T, the processes it started


class Process(Protocol):
    """What the old process needs of the one it started (``subprocess.Popen``)."""

    pid: int

    def poll(self) -> int | None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int: ...


@dataclass(frozen=True)
class Ticket:
    """What the old process tells the new one."""

    token: str  # the new process proves with it that it is the one the old process started
    port: int  # the old process serves the dashboard here; the new one takes the port over
    mode: str | None  # the mode of the runtime the old process ran; None: it ran none
    runs: list[str]  # the unfinished runs the old process worked on
    announce: bool  # the operator's messenger was told that the update started: tell it that it finished
    number: int | None  # the build number of the old process

    def write(self, folder: Path) -> Path:
        """Save the ticket as a file only this user can read, and return its path."""
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{_TICKET_PREFIX}{secrets.token_hex(8)}.json"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _PRIVATE), "w", encoding="utf-8") as out:
            json.dump(asdict(self), out)
        return path

    @staticmethod
    def take(path: Path) -> Ticket:
        """Read the ticket at ``path`` and delete the file (SetupError when it is no ticket)."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            path.unlink(missing_ok=True)
            ticket = Ticket(token=str(data["token"]), port=int(data["port"]), mode=data["mode"],
                            runs=[str(run) for run in data["runs"]], announce=bool(data["announce"]),
                            number=data["number"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SetupError(f"{HANDOVER_OPTION}: {path} is not a handover ticket ({type(exc).__name__})") from exc
        return ticket


def new_token() -> str:
    return secrets.token_urlsafe(32)


def current_executable() -> Path | None:
    """The file this program runs from; None for a program that runs from the sources."""
    return Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None


def _environment() -> dict[str, str]:
    """The environment of a separate instance of this executable: without the library path of this instance's
    unpacked files, which are deleted when this process ends."""
    env = os.environ.copy()
    if getattr(sys, "frozen", False):
        env[_RESET_ENVIRONMENT] = "1"
        for name in _LIBRARY_PATHS:
            original = env.pop(f"{name}{_ORIGINAL_SUFFIX}", None)
            if original is not None:
                env[name] = original
            else:
                env.pop(name, None)
    return env


def probe(executable: Path, folder: Path) -> BuildInfo | None:
    """Which build the file ``executable`` says it is, by running it; None when it does not start here or does
    not answer. Blocks until the file answered: call it in a thread."""
    answer = folder / _PROBE_FILE
    answer.unlink(missing_ok=True)
    try:
        done = subprocess.run([str(executable), BUILD_INFO_OPTION, str(answer)], env=_environment(), cwd=folder,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=_PROBE_TIMEOUT, check=False)
        return parse(answer.read_text(encoding="utf-8")) if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        answer.unlink(missing_ok=True)


def stage(downloaded: Path, executable: Path) -> Path:
    """Move the new file ``downloaded`` beside ``executable`` and return its new path: the exchange is then a
    rename inside one folder. UpdateError when the folder of the executable cannot be written."""
    staged = executable.with_name(f"{executable.name}{_STAGED_SUFFIX}")
    try:
        try:
            os.replace(downloaded, staged)
        except OSError:  # the download is on another file system
            shutil.copyfile(downloaded, staged)
        staged.chmod(_EXECUTABLE_MODE)
    except OSError as exc:
        staged.unlink(missing_ok=True)
        raise UpdateError(t("errors.update.not_saved", folder=executable.parent)) from exc
    return staged


def kept_file(executable: Path) -> Path:
    return executable.with_name(f"{executable.name}{KEPT_SUFFIX}")


def exchange(staged: Path, executable: Path) -> None:
    """Put ``staged`` in the place of ``executable``; the file that was there is kept as ``kept_file``. On an
    error the executable is the file it was."""
    kept = kept_file(executable)
    try:
        os.replace(executable, kept)
        try:
            os.replace(staged, executable)
        except OSError:
            os.replace(kept, executable)
            raise
    except OSError as exc:
        raise UpdateError(t("errors.update.not_saved", folder=executable.parent)) from exc


def restore(executable: Path) -> bool:
    """Put the kept file back in the place of ``executable``; False when that failed. Blocks for up to
    ``_RESTORE_ATTEMPTS * _RESTORE_PAUSE`` seconds: call it in a thread."""
    for _ in range(_RESTORE_ATTEMPTS):
        try:
            os.replace(kept_file(executable), executable)
            return True
        except PermissionError:  # Windows: the file of the process that was just ended is still in use
            time.sleep(_RESTORE_PAUSE)
        except OSError:
            return False
    return False


class _Started:
    """The process ``launch`` started. Ending it ends the processes it started too: a one-file executable runs
    the program in a child process of its own, which a kill of the parent alone would leave running."""

    def __init__(self, process: subprocess.Popen) -> None:
        self._process = process
        self.pid = process.pid

    def poll(self) -> int | None:
        return self._process.poll()

    def wait(self, timeout: float | None = None) -> int:
        return self._process.wait(timeout)

    def kill(self) -> None:
        if sys.platform == "win32":
            subprocess.run([_TASKKILL, "/F", "/T", "/PID", str(self.pid)], stdin=subprocess.DEVNULL,
                           capture_output=True, check=False)
            return
        try:
            os.killpg(self.pid, signal.SIGKILL)  # ``launch`` made the process the leader of a group of its own
        except ProcessLookupError:
            pass


def launch(executable: Path, options: list[str], ticket: Path, port: int) -> Process:
    """Start ``executable`` as the process that takes this one over. It gets a process group of its own, so what
    ends this process (the terminal's Ctrl+C, the window closing) does not end it."""
    command = [str(executable), *options, PORT_OPTION, str(port), HANDOVER_OPTION, str(ticket)]
    own_group: dict[str, Any] = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32"
                                 else {"start_new_session": True})
    return _Started(subprocess.Popen(command, env=_environment(), stdin=subprocess.DEVNULL, **own_group))


async def signal_ready(ticket: Ticket) -> None:
    """The new process: tell the old one that this process is ready to serve. SetupError when the old process
    does not accept it (it ended, or gave up waiting and went on with its own file)."""
    url = f"http://{DASHBOARD_HOST}:{ticket.port}{READY_PATH}"
    try:
        async with aiohttp.ClientSession(timeout=_READY_TIMEOUT) as session:  # loopback: no proxy of the environment
            async with session.post(url, json={"token": ticket.token}) as response:
                if response.status != 200:
                    raise SetupError(f"the running program refused the handover (HTTP {response.status})")
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise SetupError(f"the running program did not answer the handover ({type(exc).__name__})") from exc

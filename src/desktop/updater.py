"""Updating the program while it runs: look for a newer build, and when the operator asks, replace the running
program by it without closing the dashboard.

An update goes through these phases, which the page shows: the new file is downloaded and checked (``DOWNLOADING``),
started once to see that it runs here and is the build that was asked for (``VERIFYING``), the turns the agents
are in are left to end while no new one starts (``WAITING``), and the program is handed over to the new file
(``SWITCHING``, ``src/desktop/handover.py``). Until the hand-over begins the operator can cancel; a hand-over that
fails ends with the program running from the file it ran from before.

Only an executable the build workflow made is updated: it knows its build number and is one file to replace. A
program that runs from the sources looks for no build.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.build_info import BuildInfo, recorded
from src.clock import utc_now
from src.desktop import handover
from src.desktop.history import Change, Version, load, new_changes
from src.desktop.update_source import BuildSource, Candidate
from src.errors import UpdateError
from src.i18n import t
from src.paths import adw_home

log = logging.getLogger(__name__)
IDLE = "idle"  # phases of an update, as the page reads them from the status
DOWNLOADING = "downloading"
VERIFYING = "verifying"
WAITING = "waiting"
SWITCHING = "switching"
_CANCELLABLE = (DOWNLOADING, VERIFYING, WAITING)
_FOLDER = "updates"  # in $ADW_HOME: downloads and hand-over tickets, emptied at every launch
_CHECK_INTERVAL = 600  # seconds between two automatic looks for a newer build
_POLL = 0.25  # seconds between two looks at the turns that still run, and at the process that was started
_READY_TIMEOUT = 60  # seconds the new process may take to say that it is ready
_CHILD_EXIT_TIMEOUT = 10  # seconds waited for a process that was ended

Probe = Callable[[Path, Path], BuildInfo | None]
Launch = Callable[[Path, list[str], Path, int], handover.Process]


def build_label(version: str, number: int | None) -> str:
    """A build as the run title of the workflow ends: ``<version>-<run number>``."""
    return "-".join(part for part in (version, "" if number is None else str(number)) if part)


class Updater:
    def __init__(self, controller: Any, *, source: BuildSource | None = None, build: BuildInfo | None = None,
                 executable: Path | None = None, folder: Path | None = None, probe: Probe = handover.probe,
                 launch: Launch = handover.launch, ready_timeout: float = _READY_TIMEOUT):
        """``controller`` is the ``AppController`` that owns the runtime and the server. ``build`` and
        ``executable`` are this program's (default: what the executable recorded, and the file it runs from)."""
        self._controller = controller
        self._source = source or BuildSource()
        self.build = build if build is not None else recorded()
        self._executable = executable if executable is not None else handover.current_executable()
        self._folder = folder or adw_home() / _FOLDER
        self._probe, self._launch, self._ready_timeout = probe, launch, ready_timeout
        self.phase = IDLE
        self.candidate: Candidate | None = None
        self.changes: list[Change] | None = None  # what ``candidate`` holds that this build does not; None: unknown
        self.error: str | None = None  # why the last look or the last update failed
        self.checked_at: str | None = None
        self._received = self._total = 0  # bytes of the download
        self._history: list[Version] | None = None  # the versions of this build
        self._held: Any = None  # the runtime this update told to start no more turns
        self._token: str | None = None  # what the process this update started must send to be accepted
        self._task: asyncio.Task | None = None  # the update in progress
        self._closing = False  # the program is closing: an update that ends starts nothing again
        self._watch: asyncio.Task | None = None
        self._checking = asyncio.Lock()
        self._switch_now = asyncio.Event()
        self._ready = asyncio.Event()

    # ------------------------------------------------------------------ status
    @property
    def supported(self) -> bool:
        """Whether this program can be updated: an executable that knows its build number."""
        return self.build is not None and self.build.number is not None and self._executable is not None

    def status(self) -> dict[str, Any]:
        waiting = self._held.busy() if self.phase == WAITING and self._held is not None else 0
        return {"supported": self.supported, "auto": self._controller.update_check, "phase": self.phase,
                "candidate": self._candidate_shown(), "error": self.error, "checked_at": self.checked_at,
                "received": self._received, "total": self._total, "waiting": waiting,
                "interval_seconds": _CHECK_INTERVAL}

    def _candidate_shown(self) -> dict[str, Any] | None:
        if self.candidate is None:
            return None
        return {**self.candidate.as_dict(), "label": build_label(self.candidate.version, self.candidate.number)}

    async def history(self) -> dict[str, Any]:
        """The versions of this program and their changes, and what the newer build adds to them."""
        versions = await self._own_history()
        candidate = self._candidate_shown()
        if candidate is not None:
            candidate["changes"] = None if self.changes is None else [change.model_dump() for change in self.changes]
        return {"versions": [version.model_dump() for version in versions], "candidate": candidate}

    async def _own_history(self) -> list[Version]:
        if self._history is None:  # a program run from the sources asks git, which takes seconds
            self._history = await asyncio.to_thread(load)
        return self._history

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Remove what an earlier update left behind and, in a program that can be updated, look for a newer
        build from time to time."""
        shutil.rmtree(self._folder, ignore_errors=True)
        if self.supported:
            self._watch = asyncio.create_task(self._watch_builds())

    async def close(self) -> None:
        """Stop looking, and end an update that is in progress: the program goes on with its own file."""
        self._closing = True
        tasks = [task for task in (self._watch, self._task) if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)

    async def _watch_builds(self) -> None:
        while True:
            if self._controller.update_check and self.phase == IDLE:
                try:
                    await self.check()
                except UpdateError:
                    pass  # kept in ``error`` for the screen
                except Exception:  # noqa: BLE001 - the next look may succeed
                    log.exception("looking for a newer build failed")
            await asyncio.sleep(_CHECK_INTERVAL)

    # ------------------------------------------------------------------ looking for a build
    async def check(self) -> Candidate | None:
        """Look for a newer build now and return it (None: this is the newest). UpdateError when the builds
        cannot be read; the sentence is kept in ``error``."""
        if not self.supported:
            raise UpdateError(t("errors.update.unsupported"))
        assert self.build is not None
        async with self._checking:
            if self.phase != IDLE:  # an update is in progress: its build stays the one that is shown
                return self.candidate
            try:
                found = await self._source.latest(self.build)
                changes = self.changes
                if found is not None and (self.candidate is None or found.number != self.candidate.number):
                    changes = await self._changes_of(found)
            except UpdateError as exc:
                self.error = str(exc)
                raise
            if self.phase == IDLE:  # an update that began meanwhile keeps its build and the changes of that build
                self.candidate, self.error, self.checked_at = found, None, utc_now()
                self.changes = None if found is None else changes
            return self.candidate

    async def _changes_of(self, candidate: Candidate) -> list[Change] | None:
        """What ``candidate`` holds that this build does not. A build can be offered without the list: None."""
        try:
            versions = await self._source.changes(candidate)
        except UpdateError as exc:
            log.warning("the changes of build %s cannot be read: %s", candidate.number, exc)
            return None
        return None if versions is None else new_changes(versions, await self._own_history())

    # ------------------------------------------------------------------ the operator's choices
    def apply(self) -> None:
        """Start updating to the build that was found; the page follows the phases in ``status``."""
        if not self.supported:
            raise UpdateError(t("errors.update.unsupported"))
        if self.phase != IDLE:
            raise ValueError(t("errors.update.in_progress"))
        if self.candidate is None:
            raise ValueError(t("errors.update.no_candidate"))
        self.error, self._received, self._total = None, 0, self.candidate.executable.size
        self._switch_now.clear()
        self._ready.clear()
        self.phase = DOWNLOADING
        self._task = asyncio.create_task(self._apply(self.candidate))

    async def cancel(self) -> None:
        """End the update before the hand-over began."""
        if self.phase not in _CANCELLABLE or self._task is None:
            raise ValueError(t("errors.update.not_cancellable"))
        self._task.cancel()
        await asyncio.wait([self._task])

    def switch_now(self) -> None:
        """Do not wait for the turns that still run: they are ended and started again by the new process."""
        if self.phase != WAITING:
            raise ValueError(t("errors.update.not_waiting"))
        self._switch_now.set()

    def ready(self, token: object) -> bool:
        """The process this update started says that it is ready to serve. False for anyone else."""
        expected = self._token
        if (self.phase != SWITCHING or expected is None or not isinstance(token, str)
                or not hmac.compare_digest(token.encode(), expected.encode())):
            return False
        self._token = None  # accepted once
        self._ready.set()
        return True

    # ------------------------------------------------------------------ an update
    async def _apply(self, candidate: Candidate) -> None:
        assert self.build is not None and self._executable is not None
        label = build_label(candidate.version, candidate.number)
        log.info("update from build %s to build %s (%s) started", self.build.number, candidate.number, candidate.commit)
        announced = await self._controller.announce(t("update.notices.started", build=label))
        folder = self._folder / str(candidate.number)
        staged: Path | None = None
        try:
            downloaded = await self._source.download(candidate, folder, self.build, self._progress)
            self.phase = VERIFYING
            if not self._is_candidate(await asyncio.to_thread(self._probe, downloaded, folder), candidate):
                raise UpdateError(t("errors.update.not_startable"))
            staged = await asyncio.to_thread(handover.stage, downloaded, self._executable)
            self.phase = WAITING
            await self._wait_for_turns()
            self.phase = SWITCHING
            await self._hand_over(candidate, staged, announced)
        except asyncio.CancelledError:
            await self._ended(None, announced, t("update.notices.cancelled"))
            raise
        except UpdateError as exc:
            log.warning("update to build %s failed: %s", candidate.number, exc)
            await self._ended(str(exc), announced, t("update.notices.failed"))
        except Exception as exc:  # noqa: BLE001 - shown on the update screen; the program goes on
            log.exception("update to build %s failed", candidate.number)
            await self._ended(t("errors.update.unexpected", kind=type(exc).__name__), announced,
                              t("update.notices.failed"))
        finally:
            shutil.rmtree(folder, ignore_errors=True)
            if staged is not None:
                staged.unlink(missing_ok=True)  # still there when the exchange did not happen

    def _progress(self, received: int, total: int) -> None:
        self._received, self._total = received, total

    def _is_candidate(self, info: BuildInfo | None, candidate: Candidate) -> bool:
        """The file that was downloaded is the build that was asked for, made for this platform and build type."""
        assert self.build is not None
        return (info is not None and info.number == candidate.number and info.target == self.build.target
                and info.build_type == self.build.build_type and info.branch == self.build.branch)

    async def _wait_for_turns(self) -> None:
        """Tell the runtime to start no more turns and wait until those that run have ended, or the operator
        asks not to wait. A runtime the operator starts meanwhile is told the same."""
        while not self._switch_now.is_set():
            runtime = self._controller.runtime if self._controller.serving() else None
            if runtime is None:
                return
            runtime.hold()
            self._held = runtime
            if not runtime.busy():
                return
            try:
                await asyncio.wait_for(self._switch_now.wait(), _POLL)
            except TimeoutError:
                pass

    async def _ended(self, error: str | None, announced: bool, notice: str) -> None:
        """The update ended without a hand-over: the turns start again and the operator's messenger is told."""
        self.error, self.phase = error, IDLE
        held, self._held = self._held, None
        if held is not None and self._controller.runtime is held and not self._closing:
            await held.release()
        if announced:
            await self._controller.announce(notice)

    # ------------------------------------------------------------------ the hand-over
    async def _hand_over(self, candidate: Candidate, staged: Path, announced: bool) -> None:
        """Stop the runtime, put ``staged`` in the place of the executable and start it; when it says that it is
        ready, close the server and end this program. UpdateError after the program was put back as it was."""
        assert self.build is not None and self._executable is not None
        controller, executable = self._controller, self._executable
        mode = controller.mode if controller.runtime_wanted() else None
        runs = await controller.runtime.unfinished_runs() if controller.serving() else []
        await controller.stop_runtime()
        await controller.drop_kept()  # a kept file messenger holds the lock the new process must take
        self._held = None
        child: handover.Process | None = None
        ticket: Path | None = None
        exchanged = False
        try:
            controller.save_state()  # the new process opens the project and speaks the language this one saved
            await asyncio.to_thread(handover.exchange, staged, executable)
            exchanged = True
            self._token = handover.new_token()
            port = controller.server.port
            ticket = handover.Ticket(token=self._token, port=port, mode=mode, runs=runs, announce=announced,
                                     number=self.build.number).write(self._folder)
            child = self._launch(executable, controller.launch_options, ticket, port)
            if not await self._child_ready(child):
                code = child.poll()  # the only trace of why, when the new process has no console
                log.warning("build %s did not become ready: %s", candidate.number,
                            f"its process ended with code {code}" if code is not None
                            else f"no answer within {self._ready_timeout:.0f} s")
                raise UpdateError(t("errors.update.not_started"))
        except BaseException as exc:
            self._token = None
            if child is not None:
                await asyncio.to_thread(self._end, child)
            if ticket is not None:
                ticket.unlink(missing_ok=True)
            if exchanged and not await asyncio.to_thread(handover.restore, executable):
                log.error("the previous file %s could not be put back", handover.kept_file(executable))
            if mode is not None and not isinstance(exc, asyncio.CancelledError) and not self._closing:
                await controller.start_runtime(mode, resume=runs)
                await controller.started()  # before the messenger is told that the update failed
            raise
        log.info("build %s is ready (process %s): this process closes", candidate.number, child.pid)
        controller.handed_over = True
        await controller.server.stop()  # frees the port for the new process
        controller.quit()

    async def _child_ready(self, child: handover.Process) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._ready_timeout
        while not self._ready.is_set():
            if child.poll() is not None or loop.time() >= deadline:
                return False
            try:
                await asyncio.wait_for(self._ready.wait(), _POLL)
            except TimeoutError:
                pass
        return True

    @staticmethod
    def _end(child: handover.Process) -> None:
        """End the process this update started and wait until it is gone (its file is in use until then)."""
        try:
            if child.poll() is None:
                child.kill()
            child.wait(_CHILD_EXIT_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - the file is put back all the same
            log.warning("the process of the new build did not end: %s", exc)

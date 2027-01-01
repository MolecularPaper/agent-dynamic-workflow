"""Stand-ins for the tests of the program's update: the build that runs, a newer one, the place it is found in
and the process it is started as."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from src.build_info import RELEASE, BuildInfo
from src.desktop.history import Version
from src.desktop.update_source import Artifact, Candidate
from src.desktop.updater import Updater
from src.errors import UpdateError

OLD_FILE, NEW_FILE = b"the program that runs", b"the newer program"


def build(number: int | None = 17) -> BuildInfo:
    return BuildInfo(version="0.8.0", number=number, branch="dev", commit="c0ffee", build_type=RELEASE,
                     target="linux-x64", built_at="2026-12-30T05:30:00+00:00")


def candidate(number: int = 18) -> Candidate:
    return Candidate(number=number, version="0.9.0", branch="dev", commit="abc1234", built_at="2026-12-31T00:00:00Z",
                     executable=Artifact(url="https://api.github.com/x", size=len(NEW_FILE), digest="0" * 64),
                     history=None)


class Source:
    """Stands for ``BuildSource``: one newer build, whose file is ``NEW_FILE``."""

    def __init__(self, found: Candidate | None) -> None:
        self.candidate = found
        self.versions: list[Version] | None = None
        self.error: UpdateError | None = None
        self.looked = 0
        self.answer = asyncio.Event()  # a look ends when this is set
        self.answer.set()
        self.downloading = asyncio.Event()  # set once a download began
        self.finish = asyncio.Event()  # a download ends when this is set
        self.finish.set()

    async def latest(self, build: BuildInfo) -> Candidate | None:
        self.looked += 1
        await self.answer.wait()
        if self.error is not None:
            raise self.error
        return self.candidate

    async def changes(self, candidate: Candidate) -> list[Version] | None:
        return self.versions

    async def download(self, candidate: Candidate, folder: Path, build: BuildInfo, progress: Any = None) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        self.downloading.set()
        await self.finish.wait()
        path = folder / "adw-desktop"
        path.write_bytes(NEW_FILE)
        if progress is not None:
            progress(len(NEW_FILE), len(NEW_FILE))
        return path


class Process:
    """The process of the new build: one that runs (``exit_code`` None) or one that has ended."""

    pid = 4242

    def __init__(self, exit_code: int | None = None) -> None:
        self.exit_code = exit_code
        self.killed = False

    def poll(self) -> int | None:
        return self.exit_code

    def kill(self) -> None:
        self.killed, self.exit_code = True, -9

    def wait(self, timeout: float | None = None) -> int:
        assert self.exit_code is not None
        return self.exit_code


class Installed:
    """An updater of ``controller`` whose build, executable, source and new process are the test's: build 17 runs
    from ``<root>/bin/adw-desktop`` and build 18 is found."""

    def __init__(self, controller: Any, root: Path, *, process: Process | None = None,
                 answers: BuildInfo | None = build(18), ready_timeout: float = 5.0) -> None:
        """``answers``: which build the downloaded file says that it is (None: it does not start)."""
        self.executable = root / "bin" / "adw-desktop"
        self.executable.parent.mkdir()
        self.executable.write_bytes(OLD_FILE)
        self.folder = root / "home" / "updates"
        self.source = Source(candidate())
        self.process = process or Process()
        self.launched: list[tuple] = []  # (executable, options, ticket, port) of each start of the new file
        self.on_launch: Any = None  # called with the ticket and the port in place of handing out ``process``
        self.probed: list[Path] = []
        self.answers = answers
        self.updater = Updater(controller, source=self.source, build=build(), executable=self.executable,  # type: ignore[arg-type]
                               folder=self.folder, probe=self._probe, launch=self._launch, ready_timeout=ready_timeout)
        controller.updater = self.updater

    def _probe(self, executable: Path, folder: Path) -> BuildInfo | None:
        self.probed.append(executable)
        return self.answers

    def _launch(self, executable: Path, options: list[str], ticket: Path, port: int) -> Process:
        self.launched.append((executable, options, ticket, port))
        return self.on_launch(ticket, port) if self.on_launch is not None else self.process

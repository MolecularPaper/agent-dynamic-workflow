"""A CLI run as a child process that exchanges one JSON message per line over its standard streams.

The providers that drive a logged-in CLI share it: ``codex app-server`` (``src/llm/codex_app_server.py``) and
``agy`` (``src/llm/antigravity_cli.py``).

- The process gets this process's whole environment, like every CLI a provider starts (``src/secret_names.py``):
  its login is the operator's.
- One reader uses a process. A line of its output that is no JSON object is skipped.
- The last lines of its error output are kept for the message of a broken exchange (``stderr_tail``).
- It ends when its input closes; one that does not is terminated, then killed (``aclose``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_EXIT_TIMEOUT = 5.0  # seconds the process gets to end after each step of ``aclose``
# Bytes one message may have: a tool result with pictures is echoed in one line (asyncio's default is 64 KiB).
_MAX_LINE_BYTES = 64 * 1024 * 1024
_STDERR_LINES = 20  # the last lines of the process's error output that are kept
_STDERR_GRACE = 1.0  # seconds the reader of the error output gets to take what an ended process still wrote


class CliProcessClosed(Exception):
    """The process could not be started, ended or stopped answering: nothing more can be exchanged with it."""


class CliProcess:
    """A started CLI. ``name`` is what the messages of a broken exchange call it (``codex app-server``)."""

    def __init__(self, process: asyncio.subprocess.Process, name: str):
        self._process = process
        self._name = name
        self._stderr: deque[str] = deque(maxlen=_STDERR_LINES)
        self._stderr_reader = asyncio.ensure_future(self._read_stderr())

    @property
    def returncode(self) -> int | None:
        """The exit code of the process; None while it runs."""
        return self._process.returncode

    @property
    def stderr_tail(self) -> tuple[str, ...]:
        """The last lines the process wrote to its error output."""
        return tuple(self._stderr)

    async def send(self, message: dict[str, Any]) -> None:
        stdin = self._process.stdin
        try:
            if stdin is None or stdin.is_closing():
                raise BrokenPipeError("its input is closed")
            stdin.write(json.dumps(message).encode() + b"\n")
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise CliProcessClosed(self.stopped("it accepts no input")) from exc

    async def read(self) -> dict[str, Any]:
        """The next message of the process. Raises ``CliProcessClosed`` when its output ended."""
        stdout = self._process.stdout
        while True:
            try:
                line = await stdout.readline() if stdout is not None else b""
            except ValueError as exc:  # a line above ``_MAX_LINE_BYTES``: the stream cannot be followed any more
                raise CliProcessClosed(self.stopped(f"it sent a message above {_MAX_LINE_BYTES} bytes")) from exc
            if not line:
                await self._settle_stderr()
                raise CliProcessClosed(self.stopped("it closed its output"))
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            if isinstance(message, dict):
                return message
            log.debug("%s wrote a line that is no message: %r", self._name, line[:200])

    async def aclose(self) -> None:
        """Close the input of the process and wait for its end; terminate, then kill one that stays."""
        stdin = self._process.stdin
        if stdin is not None and not stdin.is_closing():
            stdin.close()
        await self._end(None, self._process.terminate, self._process.kill)

    async def kill(self) -> None:
        """End the process at once, whatever it is doing."""
        await self._end(self._process.kill)

    def stopped(self, what: str) -> str:
        """The message for an exchange that broke for ``what``, with the last error output of the process."""
        tail = " | ".join(self._stderr)
        return f"{self._name} stopped ({what})" + (f": {tail}" if tail else "")

    async def _end(self, *stops: Any) -> None:
        for stop in stops:
            if stop is not None:
                with contextlib.suppress(ProcessLookupError):
                    stop()
            try:
                await asyncio.wait_for(self._process.wait(), _EXIT_TIMEOUT)
                break
            except TimeoutError:
                continue
        try:
            await self._settle_stderr()
        finally:
            self._stderr_reader.cancel()

    async def _settle_stderr(self) -> None:
        """Let the reader of the error output take what a process that ended still wrote. A reader that an
        earlier end of the process stopped has nothing more to take: the process may be ended twice."""
        done, _ = await asyncio.wait({self._stderr_reader}, timeout=_STDERR_GRACE)
        if done and not self._stderr_reader.cancelled():
            self._stderr_reader.result()  # raises what broke the reading, if anything did

    async def _read_stderr(self) -> None:
        stderr = self._process.stderr
        while stderr is not None:
            try:
                line = await stderr.readline()
            except ValueError:  # an overlong line is dropped
                continue
            if not line:
                return
            text = line.decode(errors="replace").rstrip()
            self._stderr.append(text)
            log.debug("%s: %s", self._name, text)


async def start_cli_process(name: str, argv: Sequence[str], cwd: Path) -> CliProcess:
    """Start ``argv`` in ``cwd`` with its standard streams connected. Raises ``CliProcessClosed`` when the program
    cannot be started."""
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, cwd=cwd, limit=_MAX_LINE_BYTES)
    except OSError as exc:
        raise CliProcessClosed(f"{name} could not be started ({argv[0]}): {exc}") from exc
    return CliProcess(process, name)

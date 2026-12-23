"""The connection to ``codex app-server``, the interface of the Codex CLI for other programs.

The CLI runs as a child process and is spoken to over its standard streams: JSON-RPC 2.0 without the
``"jsonrpc"`` member, one message per line (https://developers.openai.com/codex/app-server, read 2026-12-23).
Three kinds of message arrive: the response to a request of this side (``id`` with ``result`` or ``error``), a
notification (``method`` without ``id``) and a request of the server (``method`` with ``id``), which waits for
``respond`` or ``refuse``.

- One reader uses a connection: ``request`` returns the response to its own request and keeps every other
  message that arrives meanwhile for ``receive``, in the order of arrival.
- The process is started in a directory of the operator's ADW directory (``codex_working_dir``), created for
  the operator alone: the CLI reads the settings of the directory it runs in and of those above it (``.codex``,
  ``AGENTS.md``). Those of the repository ADW works on are not the operator's, and the directory for temporary
  files is one every account of the machine can write to.
- It gets this process's whole environment, like every CLI a provider starts (``src/secret_names.py``): its
  login is the operator's.
- It ends when its input closes; one that does not is terminated, then killed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from src.paths import codex_working_dir

log = logging.getLogger(__name__)

_ARGS = ("app-server",)  # the standard streams are its default transport
_REQUEST_TIMEOUT = 60.0  # seconds a request may wait for its response: none of them waits for the model
_EXIT_TIMEOUT = 5.0  # seconds the process gets to end after each step of ``aclose``
# Bytes one message may have: a tool result with pictures is echoed in one line (asyncio's default is 64 KiB).
_MAX_LINE_BYTES = 64 * 1024 * 1024
_STDERR_LINES = 20  # the last lines of the process's error output kept for the message of a broken connection
_METHOD_NOT_FOUND = -32601  # JSON-RPC: the receiver does not serve the method
_OWNER_ONLY = 0o700  # mode of the directory the process is started in: no other account writes settings there


class AppServerClosed(Exception):
    """The process ended or stopped answering: nothing more can be exchanged on the connection."""


class AppServerError(Exception):
    """The server answered a request with an error."""

    def __init__(self, method: str, error: Any):
        detail = error.get("message") if isinstance(error, dict) else error
        super().__init__(f"{method}: {detail}")


@dataclass(frozen=True)
class ServerMessage:
    """A notification of the server, or a request of it when ``id`` is set."""

    method: str
    params: dict[str, Any] = field(default_factory=dict)
    id: int | str | None = None


class AppServerConnection:
    def __init__(self, process: asyncio.subprocess.Process):
        self._process = process
        self._last_id = 0
        self._arrived: deque[ServerMessage] = deque()
        self._stderr: deque[str] = deque(maxlen=_STDERR_LINES)
        self._stderr_reader = asyncio.ensure_future(self._read_stderr())

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a request and return its result. Raises ``AppServerError`` for an error response and
        ``AppServerClosed`` when none arrives."""
        self._last_id += 1
        request_id = self._last_id
        await self._send({"id": request_id, "method": method, "params": params or {}})
        try:
            return await asyncio.wait_for(self._response(request_id, method), _REQUEST_TIMEOUT)
        except TimeoutError as exc:
            raise AppServerClosed(f"codex app-server did not answer {method} in {_REQUEST_TIMEOUT:g}s") from exc

    async def notify(self, method: str) -> None:
        await self._send({"method": method})

    async def respond(self, request_id: int | str, result: dict[str, Any]) -> None:
        """Answer a request of the server."""
        await self._send({"id": request_id, "result": result})

    async def refuse(self, request_id: int | str, method: str) -> None:
        """Answer a request of the server that this client does not serve."""
        error = {"code": _METHOD_NOT_FOUND, "message": f"{method} is not served by this client"}
        await self._send({"id": request_id, "error": error})

    async def receive(self) -> ServerMessage:
        """The next notification or request of the server."""
        while not self._arrived:
            self._keep(await self._read())
        return self._arrived.popleft()

    async def aclose(self) -> None:
        process = self._process
        if process.stdin is not None and not process.stdin.is_closing():
            process.stdin.close()
        for stop in (None, process.terminate, process.kill):
            if stop is not None:
                with contextlib.suppress(ProcessLookupError):
                    stop()
            try:
                await asyncio.wait_for(process.wait(), _EXIT_TIMEOUT)
                break
            except TimeoutError:
                continue
        self._stderr_reader.cancel()

    async def _response(self, request_id: int, method: str) -> dict[str, Any]:
        while True:
            message = await self._read()
            if self._keep(message) or message.get("id") != request_id:
                continue  # kept for ``receive``, or the late response to a request that was given up
            if "error" in message:
                raise AppServerError(method, message["error"])
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def _keep(self, message: dict[str, Any]) -> bool:
        """Queue ``message`` for ``receive`` when the server sent it of its own accord; False for a response."""
        if "method" not in message:
            return False
        params = message.get("params")
        self._arrived.append(ServerMessage(str(message["method"]), params if isinstance(params, dict) else {},
                                           message.get("id")))
        return True

    async def _send(self, message: dict[str, Any]) -> None:
        stdin = self._process.stdin
        try:
            if stdin is None or stdin.is_closing():
                raise BrokenPipeError("its input is closed")
            stdin.write(json.dumps(message).encode() + b"\n")
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise AppServerClosed(self._closed("it accepts no input")) from exc

    async def _read(self) -> dict[str, Any]:
        stdout = self._process.stdout
        while True:
            try:
                line = await stdout.readline() if stdout is not None else b""
            except ValueError as exc:  # a line above ``_MAX_LINE_BYTES``: the stream cannot be followed any more
                raise AppServerClosed(self._closed(f"it sent a message above {_MAX_LINE_BYTES} bytes")) from exc
            if not line:
                raise AppServerClosed(self._closed("it closed its output"))
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            if isinstance(message, dict):
                return message
            log.debug("codex app-server wrote a line that is no message: %r", line[:200])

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
            log.debug("codex: %s", text)

    def _closed(self, what: str) -> str:
        tail = " | ".join(self._stderr)
        return f"codex app-server stopped ({what})" + (f": {tail}" if tail else "")


async def open_app_server(cli: str) -> AppServerConnection:
    """Start ``cli app-server``. Raises ``AppServerClosed`` when the program cannot be started."""
    cwd = codex_working_dir()
    try:
        cwd.mkdir(mode=_OWNER_ONLY, parents=True, exist_ok=True)
        process = await asyncio.create_subprocess_exec(
            cli, *_ARGS, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, cwd=cwd, limit=_MAX_LINE_BYTES)
    except OSError as exc:
        raise AppServerClosed(f"the Codex CLI could not be started ({cli}): {exc}") from exc
    return AppServerConnection(process)

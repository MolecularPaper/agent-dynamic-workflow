"""ADW's tools as an MCP server on this machine, for a CLI whose model reaches outside tools through MCP only.

The ``antigravity`` provider (``src/llm/antigravity_provider.py``) starts one for every session: the CLI is given
the address and the token of the server, and its model calls ADW's tools through it.

- Transport: the Streamable HTTP transport of the Model Context Protocol, answered with one JSON object per
  request and no event stream (source:
  https://modelcontextprotocol.io/specification/2025-11-25/basic/transports, read 2026-12-24). A notification
  is accepted with 202. GET and DELETE are answered 405: the server sends nothing on its own and keeps no session.
- Methods: ``initialize``, ``ping``, ``tools/list`` and ``tools/call``. Every other request is answered
  "method not found". ``server/discover`` is among them, the probe of the protocol revisions after 2025-11-25:
  that answer makes a client go on with ``initialize``.
- The ``MCP-Protocol-Version`` header is not checked: the methods above have one form in all the revisions the
  server names, and the probe of a newer client carries a revision the server does not name.
- Access: the server listens on the loopback address only, on a port the system picks, and every request must
  carry the token of this server (``Authorization: Bearer``). A request with an ``Origin`` header is refused: a
  web page sends one, the CLI does not.
- The calls run one at a time, in the order they arrive.
- A tool result is its text, followed by its pictures (``pictures_of``) as image content.
- A call that is still running is cancelled when its client goes away and when the server is closed.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Any

from aiohttp import hdrs, web

from src.llm.base import ToolHandler, pictures_of
from src.version import package_version

log = logging.getLogger(__name__)

_HOST = "127.0.0.1"
_PATH = "/mcp"
_SERVER_NAME = "adw"
_TOKEN_BYTES = 32
_AUTH_SCHEME = "Bearer"
# The protocol revisions whose handshake and tool methods the server answers, the newest first.
_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
# Bytes one request may have: the arguments of a tool call can hold a whole file (aiohttp's default is 1 MiB).
_MAX_REQUEST_BYTES = 64 * 1024 * 1024
_SHUTDOWN_TIMEOUT = 1.0  # seconds an open connection gets to end when the server is closed

_JSONRPC = "2.0"
# JSON-RPC error codes
_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602

# Methods of the protocol
_INITIALIZE = "initialize"
_PING = "ping"
_LIST_TOOLS = "tools/list"
_CALL_TOOL = "tools/call"


class _Refused(Exception):
    """A request the server answers with a JSON-RPC error."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _content(text: str) -> list[dict[str, str]]:
    """A tool result as the content of the protocol: its text, then its pictures."""
    shown = [{"type": "image", "data": base64.b64encode(p.data).decode("ascii"), "mimeType": p.media_type}
             for p in pictures_of(text)]
    return [{"type": "text", "text": str(text)}, *shown]


def _error(request_id: Any, code: int, message: str, status: int = HTTPStatus.OK) -> web.Response:
    return web.json_response({"jsonrpc": _JSONRPC, "id": request_id, "error": {"code": code, "message": message}},
                             status=status)


class ToolServer:
    """The MCP server of one session. ``url`` and ``token`` are what the MCP client of the CLI is given;
    ``tools_listed`` says that a client asked for the tools, which a CLI that reached the server does."""

    def __init__(self, handlers: list[ToolHandler]):
        self._handlers = {h.spec.name: h for h in handlers}
        self._one_call = asyncio.Lock()
        self._calls: set[asyncio.Task[Any]] = set()  # the requests that are running a tool
        self._runner: web.AppRunner | None = None
        self.token = secrets.token_urlsafe(_TOKEN_BYTES)
        self.url = ""
        self.tools_listed = False

    @property
    def tool_names(self) -> list[str]:
        return list(self._handlers)

    async def start(self) -> None:
        app = web.Application(client_max_size=_MAX_REQUEST_BYTES)
        app.router.add_route(hdrs.METH_ANY, _PATH, self._handle)
        self._runner = web.AppRunner(app, access_log=None, handler_cancellation=True,
                                     shutdown_timeout=_SHUTDOWN_TIMEOUT)
        await self._runner.setup()
        await web.TCPSite(self._runner, _HOST, 0).start()  # port 0: the system picks a free one
        port = self._runner.addresses[0][1]
        self.url = f"http://{_HOST}:{port}{_PATH}"

    async def aclose(self) -> None:
        for call in tuple(self._calls):
            call.cancel()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def _authorized(self, request: web.Request) -> bool:
        given = request.headers.get(hdrs.AUTHORIZATION, "")
        return hmac.compare_digest(given.encode(), f"{_AUTH_SCHEME} {self.token}".encode())

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        if hdrs.ORIGIN in request.headers:
            return web.Response(status=HTTPStatus.FORBIDDEN)
        if not self._authorized(request):
            return web.Response(status=HTTPStatus.UNAUTHORIZED, headers={hdrs.WWW_AUTHENTICATE: _AUTH_SCHEME})
        if request.method != hdrs.METH_POST:
            return web.Response(status=HTTPStatus.METHOD_NOT_ALLOWED, headers={hdrs.ALLOW: hdrs.METH_POST})
        try:
            message = await request.json()
        except ValueError:  # no JSON, or bytes that are no text
            return _error(None, _PARSE_ERROR, "the request is not JSON", HTTPStatus.BAD_REQUEST)
        if not isinstance(message, dict):
            return _error(None, _INVALID_REQUEST, "the request is not a JSON-RPC message", HTTPStatus.BAD_REQUEST)
        method, params = message.get("method"), message.get("params")
        if not isinstance(method, str) or "id" not in message:  # a response or a notification: nothing to answer
            return web.Response(status=HTTPStatus.ACCEPTED)
        try:
            result = await self._answer(method, params if isinstance(params, dict) else {})
        except _Refused as refused:
            return _error(message["id"], refused.code, str(refused))
        return web.json_response({"jsonrpc": _JSONRPC, "id": message["id"], "result": result})

    async def _answer(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == _INITIALIZE:
            asked = params.get("protocolVersion")
            return {"protocolVersion": asked if asked in _PROTOCOL_VERSIONS else _PROTOCOL_VERSIONS[0],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": _SERVER_NAME, "version": package_version()}}
        if method == _PING:
            return {}
        if method == _LIST_TOOLS:
            self.tools_listed = True
            return {"tools": [{"name": h.spec.name, "description": h.spec.description,
                               "inputSchema": h.spec.input_schema} for h in self._handlers.values()]}
        if method == _CALL_TOOL:
            return await self._call(params)
        raise _Refused(_METHOD_NOT_FOUND, f"method not found: {method}")

    async def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name, arguments = params.get("name"), params.get("arguments")
        handler = self._handlers.get(name) if isinstance(name, str) else None
        if handler is None:
            raise _Refused(_INVALID_PARAMS, f"Unknown tool: {name}")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _Refused(_INVALID_PARAMS, f"the arguments of {name} are not an object")
        task = asyncio.current_task()
        if task is not None:
            self._calls.add(task)
        try:
            async with self._one_call:
                text, is_error = await handler.call(arguments)
        finally:
            self._calls.discard(task)
        return {"content": _content(text), "isError": is_error}


@asynccontextmanager
async def serve_tools(handlers: list[ToolHandler]) -> AsyncIterator[ToolServer]:
    """A started ``ToolServer`` for ``handlers``; it is closed on the way out."""
    server = ToolServer(handlers)
    try:
        await server.start()
        yield server
    finally:
        await server.aclose()

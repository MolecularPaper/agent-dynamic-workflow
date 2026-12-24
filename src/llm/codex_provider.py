"""The models of the Codex CLI, authenticated like the ``codex`` program.

Lets ADW run agents on the operator's Codex login (e.g. a ChatGPT plan) instead of an API key. The ``codex``
program must be installed and logged in (``codex login``); ADW starts ``codex app-server`` for every turn and
speaks its protocol (``src/llm/codex_app_server.py``). No Python package is needed.

Codex runs the tool loop itself, so this is an ``AgentLoopProvider``:
- ADW's tools and the terminal ``submit`` tool are the dynamic tools of the thread (``dynamicTools``): the
  server asks this process to run each call (``item/tool/call``) and passes the answer on to the model.
- ``isolatedDynamicTools`` starts the thread without the built-in tools of Codex (shell, file edits,
  sub-agents), without MCP servers and without the instructions of the operator and the project
  (``AGENTS.md``, skills): the model gets ADW's prompts and tools only, so file access stays in ADW's
  sandboxed tools. The server ignores a parameter it does not know, so its answer must confirm the isolation
  (``isolatedDynamicTools: true``); without that no turn is started.
- Both are experimental fields of the protocol (``capabilities.experimentalApi``) and may change with the CLI.
  Checked by running codex-cli 0.180.0 against a local stand-in for the model API (2026-12-23): the model was
  sent no tool but ADW's, and a call to ``shell`` or ``apply_patch`` was answered with ``unsupported call``.
- A second barrier, should a built-in tool exist after all: the sandbox is read-only, approvals are never asked
  for, and every request of the server but a tool call is declined.
- The server has no turn limit. The model responses are counted (one usage notification each; while none has
  come, the tool calls) and the turn is interrupted once ``max_turns`` are used up.
- A failed turn names its cause (``codexErrorInfo``, with the API status where there was one): the plan limit is
  a ``UsageLimitError`` with the reset time of the exhausted window; a rejected login, a spend limit and an
  unknown model take the provider or the model out of the routing; an overload or a broken connection is
  retried. Codex retries a lost connection without end by default, which would hold the turn for as long as
  the network is down: ``unbounded_connection_retries`` is turned off so that the failure reaches the runtime.
- A session that breaks outside the model (the CLI was killed, it does not answer) is a ``TransientLLMError``;
  a request the server refuses is not retried.
- Codex reports tokens and no cost: ``usd`` stays ``None`` and the executor prices the tokens with the model
  catalog. On the login of a ChatGPT plan nobody is billed that amount, so the run budget leaves it out
  (``subscription``); with an API key it counts.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from importlib import metadata
from typing import Any

from src.llm.base import (
    INVALID_JSON,
    REJECTED_CREDENTIAL_STATUSES,
    SCOPE_MODEL,
    AgentLoopOutcome,
    AgentLoopProvider,
    LLMError,
    ProviderExhaustedError,
    RefusalError,
    TokenUsage,
    ToolHandler,
    TransientLLMError,
    TurnLimitError,
    UsageLimitError,
    is_retryable_status,
    pictures_of,
)
from src.llm.cli_process import CliProcessClosed
from src.llm.codex_app_server import AppServerConnection, AppServerError, open_app_server
from src.paths import CODEX_COMMAND, codex_cli

log = logging.getLogger(__name__)

Connect = Callable[[str], Awaitable[AppServerConnection]]

_CLIENT_NAME = "adw"
_CLIENT_TITLE = "ADW"
_DISTRIBUTION = "agent-dynamic-workflow"  # the installed package whose version the client reports
_UNKNOWN_VERSION = "0"  # reported where the package metadata is not installed (a bundled executable)
_NUDGE = "Finish this turn by calling the `submit` tool with the required fields."
_MAX_NUDGES = 2
# The isolation requires developer instructions besides the base instructions (ADW's system prompt).
_DEVELOPER_INSTRUCTIONS = "Work only with the tools you are given. " + _NUDGE
_SANDBOX = "read-only"
_APPROVAL_POLICY = "never"
_CONFIG = {"features": {"unbounded_connection_retries": False}}  # see the module docstring
_TURN_LIMIT_TEXT = "error: this turn has used all of its steps and is being ended"

# Messages of the server
_TOOL_CALL = "item/tool/call"
_USAGE_UPDATED = "thread/tokenUsage/updated"
_TURN_COMPLETED = "turn/completed"
# Requests of the server that ask for an approval, and the answer that withholds it
_APPROVALS = frozenset({"item/commandExecution/requestApproval", "item/fileChange/requestApproval"})
_DECLINE = {"decision": "decline"}

_TURN_OK = "completed"  # ``turn.status`` of a turn that ended by itself
_CHATGPT_ACCOUNT = "chatgpt"  # ``account.type`` of the login of a ChatGPT plan
_FULL_PERCENT = 100  # ``usedPercent`` of a rate limit window that is used up

# Values of ``codexErrorInfo``
_USAGE_LIMIT = "usageLimitExceeded"
_MODEL_NOT_FOUND = "modelNotFound"
_REFUSALS = frozenset({"cyberPolicy", "bioPolicy", "misalignmentPolicyViolation"})
_REJECTED = frozenset({"unauthorized", "apiKeySpendLimitExceeded", "projectSpendLimitExceeded",
                       "organizationSpendLimitExceeded", "gatewaySpendLimitExceeded"})
_OVERLOADS = frozenset({"rateLimitExceeded", "serverOverloaded", "internalServerError"})
_HTTP_STATUS = "httpStatusCode"  # member of the values that describe a failed connection to the model API


def _client_version() -> str:
    try:
        return metadata.version(_DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return _UNKNOWN_VERSION


def _usage(total: dict[str, Any]) -> TokenUsage:
    """The tokens of a thread so far. Codex counts the cached input as part of ``inputTokens``."""
    cached = int(total.get("cachedInputTokens") or 0)
    return TokenUsage(max(int(total.get("inputTokens") or 0) - cached, 0), int(total.get("outputTokens") or 0),
                      int(total.get("cacheWriteInputTokens") or 0), cached)


def _content(text: str) -> list[dict[str, str]]:
    """A tool result as the content items of the protocol: its text, then its pictures as data URLs."""
    shown = [{"type": "inputImage",
              "imageUrl": f"data:{p.media_type};base64,{base64.b64encode(p.data).decode('ascii')}"}
             for p in pictures_of(text)]
    return [{"type": "inputText", "text": str(text)}, *shown]


def _error_cause(info: Any) -> tuple[str, int | None]:
    """The name of a ``codexErrorInfo`` and the API status it carries. A plain cause is a string; a failed
    connection is an object with one member, named after the failure, that holds the status."""
    if isinstance(info, dict) and info:
        name, detail = next(iter(info.items()))
        status = detail.get(_HTTP_STATUS) if isinstance(detail, dict) else None
        return str(name), status if isinstance(status, int) else None
    return (info, None) if isinstance(info, str) else ("", None)


def _turn_error(error: dict[str, Any], usage: TokenUsage) -> LLMError:
    """The error for a turn that failed for a cause other than the plan limit."""
    info = error.get("codexErrorInfo")
    cause, status = _error_cause(info)
    text = f"codex {cause or 'error'}: {error.get('message')}"
    if cause in _REFUSALS:
        return RefusalError(text, usage=usage)
    if cause in _REJECTED or status in REJECTED_CREDENTIAL_STATUSES:
        return ProviderExhaustedError(text, usage=usage)
    if cause == _MODEL_NOT_FOUND or status == HTTPStatus.NOT_FOUND:
        return ProviderExhaustedError(text, scope=SCOPE_MODEL, usage=usage)
    connection_failed = isinstance(info, dict)  # without a status the connection itself broke
    if cause in _OVERLOADS or status == HTTPStatus.TOO_MANY_REQUESTS or (
            connection_failed and (status is None or is_retryable_status(status))):
        return TransientLLMError(text, usage=usage)
    return LLMError(text, usage=usage)


class _Thread:
    """One isolated thread of a connection: starts it, runs its turns and serves the tool calls of the model."""

    def __init__(self, connection: AppServerConnection, handlers: list[ToolHandler], max_turns: int):
        self._connection = connection
        self._handlers = {h.spec.name: h for h in handlers}
        self._max_turns = max_turns
        self._id = ""
        self._responses = 0  # model responses the server reported
        self._calls = 0  # tool calls of the model
        self.limit_reached = False
        self.usage = TokenUsage()

    async def start(self, system: str) -> None:
        tools = [{"type": "function", "name": h.spec.name, "description": h.spec.description,
                  "inputSchema": h.spec.input_schema} for h in self._handlers.values()]
        started = await self._connection.request("thread/start", {
            "baseInstructions": system, "developerInstructions": _DEVELOPER_INSTRUCTIONS, "dynamicTools": tools,
            "isolatedDynamicTools": True, "environments": [], "ephemeral": True,
            "sandbox": _SANDBOX, "approvalPolicy": _APPROVAL_POLICY, "config": _CONFIG})
        if started.get("isolatedDynamicTools") is not True:
            raise ProviderExhaustedError("this Codex CLI did not confirm a thread without its built-in tools "
                                         "(isolatedDynamicTools); update the Codex CLI")
        self._id = str((started.get("thread") or {}).get("id") or "")

    async def turn(self, text: str, model: str, effort: str | None) -> dict[str, Any]:
        """Run one turn to its end and return it as the server reports it (``status``, ``error``)."""
        params: dict[str, Any] = {"threadId": self._id, "input": [{"type": "text", "text": text}], "model": model}
        if effort is not None:
            params["effort"] = effort
        await self._connection.request("turn/start", params)
        while True:
            message = await self._connection.receive()
            if message.id is not None:
                if message.method == _TOOL_CALL:
                    await self._serve(message.id, message.params)
                else:
                    await self._decline(message.id, message.method)
            elif message.method == _USAGE_UPDATED:
                self.usage = _usage((message.params.get("tokenUsage") or {}).get("total") or {})
                self._responses += 1
            elif message.method == _TURN_COMPLETED:
                turn = message.params.get("turn")
                return turn if isinstance(turn, dict) else {}

    async def _serve(self, request_id: int | str, call: dict[str, Any]) -> None:
        """Answer a tool call of the model: with the tool's result, or with an error once the steps are used up
        (the turn is then interrupted)."""
        name, arguments = str(call.get("tool")), call.get("arguments")
        handler = self._handlers.get(name)
        self._calls += 1
        # The call belongs to the model response that follows the reported ones.
        used_up = (self._responses or self._calls - 1) >= self._max_turns
        if used_up:
            text, is_error = _TURN_LIMIT_TEXT, True
        elif handler is None:
            text, is_error = f"error: unknown tool {name!r}", True
        else:
            text, is_error = await handler.call(arguments if isinstance(arguments, dict)
                                                else {INVALID_JSON: str(arguments)})
        await self._connection.respond(request_id, {"contentItems": _content(text), "success": not is_error})
        if used_up and not self.limit_reached:
            self.limit_reached = True
            with contextlib.suppress(AppServerError):  # the turn ended by itself meanwhile
                await self._connection.request("turn/interrupt", {"threadId": self._id, "turnId": call.get("turnId")})

    async def _decline(self, request_id: int | str, method: str) -> None:
        log.warning("codex asked for %s in a thread that has ADW's tools only: declined", method)
        if method in _APPROVALS:
            await self._connection.respond(request_id, _DECLINE)
        else:
            await self._connection.refuse(request_id, method)


class CodexProvider(AgentLoopProvider):
    def __init__(self, cli_path: str | None = None, connect: Connect = open_app_server):
        self.name = "codex"
        self.cli_path = cli_path
        self._connect = connect
        self._account: str | None = None  # ``account.type`` of the last session; None before the first one

    @property
    def subscription(self) -> bool:
        return self._account == _CHATGPT_ACCOUNT

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[AppServerConnection]:
        """A connection to a newly started ``codex app-server`` that has completed its handshake."""
        connection = await self._connect(codex_cli(self.cli_path) or CODEX_COMMAND)
        try:
            await connection.request("initialize", {
                "clientInfo": {"name": _CLIENT_NAME, "title": _CLIENT_TITLE, "version": _client_version()},
                "capabilities": {"experimentalApi": True}})
            await connection.notify("initialized")
            yield connection
        finally:
            await connection.aclose()

    async def _note_account(self, connection: AppServerConnection) -> None:
        """Remember what pays for the sessions; refuse to go on without the login the model API requires."""
        answer = await connection.request("account/read")
        account = answer.get("account")
        if not isinstance(account, dict):
            if answer.get("requiresOpenaiAuth"):
                raise ProviderExhaustedError("the Codex CLI is not logged in; run `codex login` on this machine")
            account = {}
        kind = str(account.get("type") or "")
        if kind != _CHATGPT_ACCOUNT and kind != self._account:
            log.warning("the Codex session is not paid with the login of a ChatGPT plan (account type: %s): "
                        "its cost counts toward the run budget", kind or "none")
        self._account = kind

    @staticmethod
    async def _limit_reset(connection: AppServerConnection) -> float | None:
        """When the plan limit that ended a turn resets (epoch seconds): the latest reset of the windows that are
        used up. None when the server does not say."""
        try:
            limits = (await connection.request("account/rateLimits/read")).get("rateLimits")
        except (AppServerError, CliProcessClosed) as exc:
            log.debug("the Codex rate limits could not be read: %s", exc)
            return None
        windows = [limits.get(name) for name in ("primary", "secondary")] if isinstance(limits, dict) else []
        resets = [w["resetsAt"] for w in windows
                  if isinstance(w, dict) and w.get("resetsAt") and (w.get("usedPercent") or 0) >= _FULL_PERCENT]
        return float(max(resets)) if resets else None

    async def run_agent(self, *, model: str, system: str, prompt: str, handlers: list[ToolHandler],
                        effort: str | None, max_turns: int, done: Callable[[], bool]) -> AgentLoopOutcome:
        usage = TokenUsage()
        try:
            async with self._session() as connection:
                await self._note_account(connection)
                thread = _Thread(connection, handlers, max_turns)
                await thread.start(system)
                message = prompt
                for _ in range(1 + _MAX_NUDGES):
                    try:
                        turn = await thread.turn(message, model, effort)
                    finally:
                        usage = thread.usage
                    if done():  # an accepted result is kept whatever ended the turn
                        break
                    if thread.limit_reached:
                        raise TurnLimitError(f"codex used all {max_turns} steps of the turn", usage=usage)
                    error = turn.get("error")
                    if isinstance(error, dict):
                        if _error_cause(error.get("codexErrorInfo"))[0] == _USAGE_LIMIT:
                            raise UsageLimitError(f"Codex usage limit reached: {error.get('message')}",
                                                  await self._limit_reset(connection), usage=usage)
                        raise _turn_error(error, usage)
                    if turn.get("status") != _TURN_OK:
                        raise LLMError(f"codex ended the turn as {turn.get('status')!r}", usage=usage)
                    message = _NUDGE
        except (LLMError, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001 - the session broke outside the model: see the module docstring
            if done():  # the result was accepted before the session broke: keep it
                return AgentLoopOutcome(usage=usage)
            if isinstance(exc, AppServerError):  # the server refused a request: repeating it changes nothing
                raise LLMError(f"codex refused a request ({exc})", usage=usage) from exc
            raise TransientLLMError(f"codex session failed ({type(exc).__name__}): {exc}", usage=usage) from exc
        return AgentLoopOutcome(usage=usage)

    async def list_models(self) -> list[str]:
        try:
            async with self._session() as connection:
                ids: list[str] = []
                cursor: str | None = None
                while True:
                    page = await connection.request("model/list", {"cursor": cursor} if cursor else None)
                    ids += [str(m["id"]) for m in page.get("data") or [] if isinstance(m, dict) and m.get("id")]
                    cursor = page.get("nextCursor")
                    if not cursor:
                        return ids
        except (AppServerError, CliProcessClosed) as exc:
            raise LLMError(f"codex could not list its models: {exc}") from exc

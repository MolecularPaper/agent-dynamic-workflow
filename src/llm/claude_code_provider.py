"""Claude through Claude Code (the Claude Agent SDK), authenticated like the ``claude`` CLI.

Lets ADW run its Claude agents on the operator's Claude Code login (e.g. a Pro/Max subscription)
instead of an API key. Optional extra: ``pip install agent-dynamic-workflow[claude-code]``; the
``claude`` CLI must be installed and logged in.

Claude Code runs the tool loop itself, so this is an ``AgentLoopProvider``:
- ADW's tools and the terminal ``submit`` tool are exposed as an in-process MCP server
  (``create_sdk_mcp_server``); every built-in Claude Code tool is disabled (``tools=[]``) and only
  the MCP tools are allowed, so file access stays in ADW's sandboxed tools.
- ``setting_sources=[]``: no user/project settings or CLAUDE.md are loaded into the agents.
- ``strict_mcp_config``: only the MCP server given here is loaded. Without it Claude Code adds the MCP servers
  of the logged-in account (the claude.ai connectors). The agents cannot call them, the permission mode refuses,
  but their definitions are sent with every model call (measured on one host: 111,000 input tokens where 900
  were ADW's own). ``ENABLE_CLAUDEAI_MCP_SERVERS=false`` says the same to the CLI by its environment, and a
  session that still reports a tool ADW did not give it is logged as a warning, once per set of tools
  (``foreign_tools``). What a turn carries is measured where a host is checked before a run.
- Permission mode ``default`` (``bypassPermissions`` is refused when running as root); the allowed
  MCP tools need no approval.
- A turn that fails while a ``rate_limit_event`` reports status ``rejected`` (or with API status 429)
  means the plan limit is exhausted: it is raised as ``UsageLimitError`` with the reset time so the
  runtime pauses instead of failing the run. The event alone is not enough: it also accompanies turns
  that still succeeded as the window went over its limit.
- A session that breaks outside the model (the CLI was killed, its start-up handshake timed out, the login
  was not readable for a moment, the connection dropped) is a ``TransientLLMError``: the message that started
  the turn stays pending and is retried after a cooldown. A rejected login (401/403) is treated the same way:
  Claude runs the Management agents, so there is nothing to move to, and the run waits for the operator to
  log in again instead of losing the message.
- ``CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK`` is set for this process: before every session the SDK starts the CLI
  once more (``claude -v``, two seconds allowed) only to warn about an old CLI. ADW runs the CLI bundled with
  the SDK version it requires, and on a slow host the extra start runs out of its two seconds and is abandoned,
  which asyncio logs as "child process ... exit status already read".
- ``total_cost_usd`` is Claude Code's list-price estimate. When no cost is reported, ``usd`` stays ``None`` so
  the executor prices the tokens with the model catalog instead of booking the turn as free.
- On the login of a subscription that estimate is billed to nobody, so the run budget leaves it out
  (``subscription``): the executor books it as ``Usage.subscription_usd``. A session whose init message names an
  API key (``apiKeySource``: the ``ANTHROPIC_API_KEY`` variable, an ``apiKeyHelper``, a key made by ``/login`` with
  a Console account) is billed for its tokens and stays in the budget, which is logged as a warning when it
  begins. The CLI answers ``none`` for a login, and also for a bearer token and a third-party cloud provider,
  which this cannot tell apart.

API reference: https://code.claude.com/docs/en/agent-sdk/python
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from collections.abc import Callable
from http import HTTPStatus
from typing import Any

from src.errors import SetupError
from src.llm.base import (
    REJECTED_CREDENTIAL_STATUSES,
    STOP_REFUSAL,
    AgentLoopOutcome,
    AgentLoopProvider,
    LLMError,
    RefusalError,
    TokenUsage,
    ToolHandler,
    TransientLLMError,
    TurnLimitError,
    UsageLimitError,
    is_retryable_status,
    pictures_of,
)

log = logging.getLogger(__name__)
_SERVER = "adw"
_SESSION_ENV = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}  # the account's connectors stay out of the agents' sessions
_SKIP_VERSION_CHECK = "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"
_NUDGE = "Finish this turn by calling the `submit` tool with the required fields."
_MAX_NUDGES = 2
_TOOL_PREFIX = f"mcp__{_SERVER}__"  # Claude Code's name for a tool of the ADW MCP server starts with it
_FOREIGN_TOOLS_NAMED = 6  # how many foreign tools a warning lists by name
_INIT_SUBTYPE = "init"  # the first system message of a session, which lists its tools
_KEY_SOURCE = "apiKeySource"  # field of the init message: where the credential of the API requests came from
# Values of it that name no API key: the session runs on the login of the CLI (``oauth`` in older CLIs).
_LOGIN_SOURCES = frozenset({"none", "oauth"})
_MAX_TURNS_SUBTYPE = "error_max_turns"  # result subtype of a session stopped at ``max_turns``
_LIMIT_REJECTED = "rejected"  # ``rate_limit_info.status`` of a window that is over its limit
# A failed turn with this API status met the plan limit: the run pauses (``UsageLimitError``), nothing is retried.
_USAGE_LIMIT_STATUS = HTTPStatus.TOO_MANY_REQUESTS


def _usage(raw: dict[str, Any] | None) -> TokenUsage:
    raw = raw or {}
    return TokenUsage(int(raw.get("input_tokens") or 0), int(raw.get("output_tokens") or 0),
                      int(raw.get("cache_creation_input_tokens") or 0), int(raw.get("cache_read_input_tokens") or 0))


def _init_data(message: Any) -> dict[str, Any] | None:
    """The fields of a session's init message; None for any other message."""
    data = getattr(message, "data", None)
    return data if getattr(message, "subtype", None) == _INIT_SUBTYPE and isinstance(data, dict) else None


def foreign_tools(message: Any) -> list[str]:
    """Tools in a session's init message that ADW did not give it (``[]`` for any other message). The built-in
    tools are off and the only MCP server is ADW's, so every tool of a session is ``mcp__adw__*``."""
    data = _init_data(message)
    if data is None:
        return []
    return sorted(str(t) for t in data.get("tools") or [] if not str(t).startswith(_TOOL_PREFIX))


def api_key_source(message: Any) -> str | None:
    """Where the API key that pays for a session comes from, as its init message names it. None when the session
    uses no API key (the login of the CLI), when the CLI names no source, and for any other message."""
    data = _init_data(message)
    source = str(data.get(_KEY_SOURCE) or "") if data is not None else ""
    return source if source and source not in _LOGIN_SOURCES else None


def _add(a: TokenUsage, b: TokenUsage) -> TokenUsage:
    return TokenUsage(a.input_tokens + b.input_tokens, a.output_tokens + b.output_tokens,
                      a.cache_write_tokens + b.cache_write_tokens, a.cache_read_tokens + b.cache_read_tokens)


class ClaudeCodeProvider(AgentLoopProvider):
    def __init__(self, cli_path: str | None = None, sdk: Any = None):
        if sdk is None:
            try:
                import claude_agent_sdk as sdk
            except ImportError as exc:  # pragma: no cover - depends on optional extra
                raise SetupError("프로바이더 종류 claude_code에는 claude-agent-sdk가 필요합니다. 'claude-code' 추가 구성 "
                                 "요소를 설치하세요(pip install 'agent-dynamic-workflow[claude-code]').") from exc
        self.name = "claude_code"
        self.sdk = sdk
        self.cli_path = cli_path
        os.environ.setdefault(_SKIP_VERSION_CHECK, "1")  # read by the SDK in this process: see the module docstring
        self._warned: set[tuple[str, ...]] = set()
        self._key_source: str | None = None  # the API key the last session was paid with; None: the login

    @property
    def subscription(self) -> bool:
        return self._key_source is None

    def _note_credential(self, message: Any) -> None:
        """Remember what pays for the sessions, as an init message says it, and warn when that becomes an API key."""
        if _init_data(message) is None:
            return
        source = api_key_source(message)
        if source is not None and source != self._key_source:
            log.warning("the Claude Code session is paid with an API key (%s), not with the login of a subscription: "
                        "its cost counts toward the run budget", source)
        self._key_source = source

    def _warn_foreign(self, tools: list[str]) -> None:
        if tools and tuple(tools) not in self._warned:
            self._warned.add(tuple(tools))
            log.warning("the Claude Code session carries %d tool(s) that ADW did not give it (%s%s): their definitions "
                        "cost input tokens on every model call. Check the MCP servers and plugins this host's Claude "
                        "Code loads.", len(tools), ", ".join(tools[:_FOREIGN_TOOLS_NAMED]),
                        " ..." if len(tools) > _FOREIGN_TOOLS_NAMED else "")

    def _server(self, handlers: list[ToolHandler]) -> Any:
        tools = []
        for h in handlers:
            async def fn(args: dict[str, Any], h: ToolHandler = h) -> dict[str, Any]:
                text, is_error = await h.call(args)
                shown = [{"type": "image", "data": base64.b64encode(p.data).decode("ascii"), "mimeType": p.media_type}
                         for p in pictures_of(text)]
                return {"content": [{"type": "text", "text": str(text)}, *shown], "is_error": is_error}
            tools.append(self.sdk.tool(h.spec.name, h.spec.description, h.spec.input_schema)(fn))
        return self.sdk.create_sdk_mcp_server(_SERVER, tools=tools)

    async def run_agent(self, *, model: str, system: str, prompt: str, handlers: list[ToolHandler],
                        effort: str | None, max_turns: int, done: Callable[[], bool]) -> AgentLoopOutcome:
        sdk = self.sdk
        options = sdk.ClaudeAgentOptions(
            system_prompt=system,
            tools=[],  # no built-in Claude Code tools
            allowed_tools=[_TOOL_PREFIX + h.spec.name for h in handlers],
            mcp_servers={_SERVER: self._server(handlers)},
            model=model,
            max_turns=max_turns,
            permission_mode="default",
            setting_sources=[],
            strict_mcp_config=True,  # no MCP server but ADW's: see the module docstring
            env=dict(_SESSION_ENV),
            effort=effort,
            cli_path=self.cli_path,
            stderr=lambda line: log.debug("claude: %s", line),
        )
        usage = TokenUsage()
        usd: float | None = None  # None until Claude Code reports a cost: the executor prices the tokens
        try:
            async with sdk.ClaudeSDKClient(options=options) as client:
                message = prompt
                for _ in range(1 + _MAX_NUDGES):
                    await client.query(message)
                    limit_reset: float | None = None
                    limited = False
                    result = None
                    async for m in client.receive_response():
                        if isinstance(m, sdk.RateLimitEvent) and m.rate_limit_info.status == _LIMIT_REJECTED:
                            limited, limit_reset = True, m.rate_limit_info.resets_at
                        elif isinstance(m, sdk.ResultMessage):
                            result = m
                        else:
                            self._warn_foreign(foreign_tools(m))
                            self._note_credential(m)
                    if result is not None:
                        usage = _add(usage, _usage(result.usage))  # usage is per query
                        if result.total_cost_usd is not None:
                            usd = result.total_cost_usd  # cost is cumulative over the client session
                    failed = result is None or result.is_error
                    # A "rejected" rate-limit event also accompanies turns that still succeeded (the window
                    # just went over its limit), so it only means a pause when the turn itself failed; a
                    # submission accepted before the limit hit is kept, the next turn meets the limit instead.
                    at_limit = limited or (result is not None and result.api_error_status == _USAGE_LIMIT_STATUS)
                    if failed and not done() and at_limit:
                        raise UsageLimitError("Claude usage limit reached", limit_reset, usage=usage, usd=usd)
                    if result is not None and result.stop_reason == STOP_REFUSAL:
                        raise RefusalError("request declined", usage=usage, usd=usd)
                    if result is not None and result.is_error and not done():
                        raise _result_error(result, usage, usd)
                    if done():
                        break
                    message = _NUDGE
        except (LLMError, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001 - the session broke outside the model: see the module docstring
            if done():  # the result was accepted before the session broke: keep it
                return AgentLoopOutcome(usage=usage, usd=usd)
            raise TransientLLMError(f"claude code session failed ({type(exc).__name__}): {exc}",
                                    usage=usage, usd=usd) from exc
        return AgentLoopOutcome(usage=usage, usd=usd)


def _result_error(result: Any, usage: TokenUsage, usd: float | None) -> LLMError:
    """The error for a turn Claude Code ended with ``is_error`` (no accepted submission)."""
    status = result.api_error_status or 0
    subtype = str(result.subtype or "")
    error = f"claude code {subtype}: {result.errors or result.result}"
    if subtype == _MAX_TURNS_SUBTYPE:
        return TurnLimitError(error, usage=usage, usd=usd)
    # Retried besides the statuses every provider retries: a rejected login (401/403). Waiting for the operator
    # (a cooldown) loses nothing; failing the turn for good would drop the message of an organization that has
    # no other provider for its Management.
    if is_retryable_status(status, REJECTED_CREDENTIAL_STATUSES):
        return TransientLLMError(error, usage=usage, usd=usd)
    return LLMError(error, usage=usage, usd=usd)


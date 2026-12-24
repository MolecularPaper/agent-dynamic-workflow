"""Models through the login of the Antigravity CLI (``agy``).

Lets ADW run agents on the operator's Antigravity login (the plan of a Google account) instead of an API key.
The ``agy`` program must be installed and logged in (``agy login``); ADW starts it for every turn of an agent
(``src/llm/antigravity_cli.py``, which also says what was observed of the CLI and when). No Python package is
needed.

The CLI runs the tool loop itself, so this is an ``AgentLoopProvider``:
- ADW's tools and the terminal ``submit`` tool are served by an MCP server inside this process
  (``src/llm/mcp_http.py``); only the session is given its address and its token.
- The session runs an agent of its own that has none of the file, command and browser tools of the CLI, and its
  settings deny those tools and allow the MCP server alone: file access stays in ADW's sandboxed tools. The CLI
  must confirm that it runs that agent (``init``); without that no prompt is sent.
- A second barrier: every tool call is reported while it runs, and a session whose model runs a tool that is not
  ADW's is stopped at once. The three tools the CLI leaves the agent count among them.
- The CLI has no turn limit. The responses of the model are counted (one finished step each) and the process is
  stopped once the model made more than ``max_turns``.
- An accepted result ends the session at once: the closing words of the model would be one more request that
  carries the whole conversation.
- A session that ends its work without a result is asked for it again, ``MAX_NUDGES`` times.
- A failed prompt is a ``UsageLimitError`` when a limit of the plan is used up (``agy usage --json``), with the
  time that limit is full again. Otherwise the gRPC status the CLI names decides
  (https://grpc.io/docs/guides/status-codes/): a rejected login takes the provider out of the routing; an
  unavailable service, an exhausted resource and whatever the CLI itself calls retryable are retried. Only the
  status ``UNKNOWN`` was observed (2026-12-24); the others are read by their documented meaning.
- A session that breaks outside the model (the CLI was killed, it does not start) is a ``TransientLLMError``.
- The effort is part of the model id (``gemini-helium-high``), so ``effort`` is not passed on.
- The CLI reports tokens and no cost: ``usd`` stays ``None`` and the executor prices the tokens with the model
  catalog. On the login of an account nobody is billed that amount, so the run budget leaves it out
  (``subscription``).
- The CLI keeps every conversation in its own directory (``~/.gemini/antigravity-cli``). ADW does not delete it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from src.llm.antigravity_cli import (
    AGENT,
    AntigravityCli,
    AntigravitySession,
    CliFailure,
    ModelResponse,
    NotLoggedIn,
    PlanLimit,
    PromptEnd,
    ToolStep,
)
from src.llm.base import (
    MAX_NUDGES,
    SUBMIT_NUDGE,
    AgentLoopOutcome,
    AgentLoopProvider,
    LLMError,
    ProviderExhaustedError,
    TokenUsage,
    ToolHandler,
    TransientLLMError,
    TurnLimitError,
    UsageLimitError,
)
from src.llm.cli_process import CliProcessClosed
from src.llm.mcp_http import serve_tools
from src.paths import ANTIGRAVITY_COMMAND, antigravity_cli

log = logging.getLogger(__name__)

MakeCli = Callable[[str], AntigravityCli]

# A limit of the plan counts as used up below this fraction: two readings of one account differ by up to 0.008,
# and what is left below it does not carry a turn.
_USED_UP_BELOW = 0.02
# Names of the gRPC statuses of a failed prompt
_REJECTED = frozenset({"UNAUTHENTICATED", "PERMISSION_DENIED"})
_RETRIED = frozenset({"UNAVAILABLE", "RESOURCE_EXHAUSTED"})


def _tokens(usage: TokenUsage) -> int:
    return usage.total_input + usage.output_tokens


class _Turn:
    """One session at work: sends the prompts, follows the events and keeps count of what the model used."""

    def __init__(self, session: AntigravitySession, max_turns: int, done: Callable[[], bool]):
        self._session = session
        self._max_turns = max_turns
        self._done = done
        self._responses = 0
        self.usage = TokenUsage()

    async def prompt(self, text: str) -> PromptEnd | None:
        """Send a prompt and follow the work on it to its end. None once a result was accepted."""
        await self._session.prompt(text)
        while True:
            event = await self._session.read()
            if isinstance(event, ModelResponse):
                self._responses += 1
                self.usage = self.usage + event.usage
            elif isinstance(event, PromptEnd) and _tokens(event.usage) > _tokens(self.usage):
                self.usage = event.usage  # the CLI's own count of the session
            if self._done():
                return None
            if isinstance(event, ToolStep) and not event.own:
                raise LLMError(f"antigravity ran {event.name!r}, a tool that is not ADW's: the session was stopped",
                               usage=self.usage)
            if self._responses > self._max_turns:
                raise TurnLimitError(f"antigravity used all {self._max_turns} steps of the turn", usage=self.usage)
            if isinstance(event, PromptEnd):
                return event


class AntigravityProvider(AgentLoopProvider):
    def __init__(self, cli_path: str | None = None, cli: MakeCli = AntigravityCli):
        self.name = "antigravity"
        self.cli_path = cli_path
        self._make_cli = cli
        self._account: bool | None = None  # whether the login is an account's; None until it was read

    @property
    def subscription(self) -> bool:
        return self._account is True

    def _cli(self) -> AntigravityCli:
        return self._make_cli(antigravity_cli(self.cli_path) or ANTIGRAVITY_COMMAND)

    async def _note_login(self, cli: AntigravityCli) -> None:
        """Remember what pays for the sessions; refuse to go on without a login."""
        if self._account is not None:
            return
        try:
            self._account = await cli.account_login()
        except NotLoggedIn as exc:
            raise ProviderExhaustedError(
                "the Antigravity CLI is not logged in; run `agy login` on this machine") from exc
        if not self._account:
            log.warning("the Antigravity session is not paid with the login of an account: "
                        "its cost counts toward the run budget")

    @staticmethod
    async def _used_up(cli: AntigravityCli) -> PlanLimit | None:
        """The limit of the plan that is used up: the one that is full again last. None when none is, or when
        the CLI does not say."""
        try:
            limits = await cli.plan_limits()
        except CliProcessClosed as exc:
            log.debug("the Antigravity plan limits could not be read: %s", exc)
            return None
        used_up = [limit for limit in limits if limit.remaining <= _USED_UP_BELOW]
        return max(used_up, key=lambda limit: limit.resets_at or 0.0) if used_up else None

    async def _failure(self, cli: AntigravityCli, error: str, told: CliFailure | None,
                       usage: TokenUsage) -> LLMError:
        """The error for a prompt that failed with ``error``; ``told`` is what the CLI wrote about it."""
        limit = await self._used_up(cli)
        if limit is not None:
            return UsageLimitError(f"Antigravity plan limit reached: {error}", limit.resets_at, usage=usage)
        status = told.status if told is not None else ""
        text = f"antigravity {status or 'error'}: {error}"
        if status in _REJECTED:
            self._account = None  # the login is read again before the next session
            return ProviderExhaustedError(text, usage=usage)
        if status in _RETRIED or (told is not None and told.retryable):
            return TransientLLMError(text, usage=usage)
        return LLMError(text, usage=usage)

    async def run_agent(self, *, model: str, system: str, prompt: str, handlers: list[ToolHandler],
                        effort: str | None, max_turns: int, done: Callable[[], bool]) -> AgentLoopOutcome:
        usage = TokenUsage()
        cli = self._cli()
        try:
            await self._note_login(cli)
            async with serve_tools(handlers) as server:
                session = await cli.start_session(model=model, system=system, url=server.url, token=server.token,
                                                  tools=server.tool_names)
                turn = _Turn(session, max_turns, done)
                try:
                    agent = await session.started()
                    if agent != AGENT:
                        raise ProviderExhaustedError(
                            f"the Antigravity CLI runs the agent {agent!r} and not the one ADW defines, which has "
                            "no tool but ADW's: no prompt was sent")
                    message = prompt
                    for _ in range(1 + MAX_NUDGES):
                        try:
                            end = await turn.prompt(message)
                        finally:
                            usage = turn.usage
                        if end is None:  # a result was accepted
                            break
                        if end.error is not None:
                            await session.aclose()  # the CLI ends after a failed prompt: its last words are read
                            raise await self._failure(cli, end.error, session.failure(), usage)
                        if not server.tools_listed:
                            raise ProviderExhaustedError(
                                "the Antigravity CLI did not connect to the tool server of ADW on this machine "
                                f"({server.url})", usage=usage)
                        message = SUBMIT_NUDGE
                finally:
                    await session.kill()
        except (LLMError, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001 - the session broke outside the model: see the module docstring
            if done():  # the result was accepted before the session broke: keep it
                return AgentLoopOutcome(usage=usage)
            raise TransientLLMError(f"antigravity session failed ({type(exc).__name__}): {exc}", usage=usage) from exc
        return AgentLoopOutcome(usage=usage)

    async def list_models(self) -> list[str]:
        try:
            return await self._cli().models()
        except CliProcessClosed as exc:
            raise LLMError(f"antigravity could not list its models: {exc}") from exc

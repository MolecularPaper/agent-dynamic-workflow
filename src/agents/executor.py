"""Provider-neutral agent loop.

The agent works with its tools and must finish by calling the terminal ``submit``
tool whose input schema is the turn's pydantic output model. Invalid submissions
are returned as tool errors so the model can correct them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from src.agents.trace import (
    NULL_TURN,
    OUTCOME_ERROR,
    OUTCOME_PROVIDER_EXHAUSTED,
    OUTCOME_PROVIDER_UNAVAILABLE,
    OUTCOME_SUBMITTED,
    OUTCOME_TURN_LIMIT,
    OUTCOME_USAGE_LIMIT,
    TraceWriter,
    TurnTrace,
    system_digest,
)
from src.config import WorkflowConfig
from src.domain.envelope import Usage
from src.llm.base import (
    INVALID_JSON,
    AgentLoopOutcome,
    AgentLoopProvider,
    ChatMessage,
    Completion,
    CompletionRequest,
    LLMError,
    LLMProvider,
    ProviderExhaustedError,
    TokenUsage,
    ToolHandler,
    ToolSpec,
    TransientLLMError,
    TurnLimitError,
    UsageLimitError,
    keep_pictures,
    pictures_of,
)
from src.llm.catalog import ModelCatalog, ModelInfo
from src.tools.base import ToolBox, ToolDenied
from src.tools.fs import DELETE_FILE, EDIT_FILE, REVERT_FILE, WRITE_FILE

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)
_SUBMIT = "submit"
Check = Callable[[Any], Awaitable[str | None]]


class AgentError(RuntimeError):
    """A turn failed; ``usage`` carries what was spent before the failure so it still reaches the ledger."""

    def __init__(self, message: str, usage: Usage | None = None):
        super().__init__(message)
        self.usage = usage


class UsageLimitReached(AgentError):
    """The model plan's usage limit is exhausted (e.g. a Claude subscription); retry after ``resets_at``.
    ``provider`` names the configured provider whose agents must wait (the others keep working)."""

    def __init__(self, message: str, resets_at: float | None, usage: Usage | None = None,
                 provider: str | None = None):
        super().__init__(message, usage)
        self.resets_at = resets_at
        self.provider = provider


class ProviderUnavailable(AgentError):
    """A provider kept failing with transient errors (429, 5xx, network) after every retry, or named a wait
    longer than a turn should sleep through (``retry_after`` seconds, e.g. a daily quota); ``__cause__`` is the
    last ``TransientLLMError``. The runtime parks the provider's messages: for ``retry_after`` when the
    provider gave it, else for the next step of its own cooldown schedule."""

    def __init__(self, message: str, provider: str, usage: Usage | None = None, *, model: str | None = None,
                 retry_after: float | None = None):
        super().__init__(message, usage)
        self.provider = provider
        self.model = model
        self.retry_after = retry_after


class ProviderExhausted(AgentError):
    """The provider (``scope="provider"``) or the model (``scope="model"``) cannot serve this account at all
    (``ProviderExhaustedError``): the runtime takes it out of the routing and moves its agents elsewhere."""

    def __init__(self, message: str, provider: str, model: str, scope: str, usage: Usage | None = None):
        super().__init__(message, usage)
        self.provider = provider
        self.model = model
        self.scope = scope


class TurnLimitReached(AgentError):
    """The agent used every step of the turn (or kept repeating one tool call) without a valid submission.
    Not a provider failure: a fresh attempt may finish, so the runtime retries the message a bounded number
    of times before it reports it as undeliverable."""


_MUTATING_TOOLS = frozenset({WRITE_FILE, EDIT_FILE, DELETE_FILE, REVERT_FILE})
_LOOP_ABORT_BLOCKS = 5  # blocked repeats after which a turn-loop turn is ended (the agent ignores the errors)
_IDLE_NOTE_EVERY = 15  # calls between two notes to an agent that keeps calling tools without changing a file
_RETRY_DELAYS = (2, 4, 8, 16)  # seconds before each retry of a transient provider error
_MAX_RETRY_WAIT = 60.0  # seconds: a provider's own retry hint above this is left to the runtime's cooldown
_WORKFLOW_DEFAULTS = WorkflowConfig()  # an executor built without limits uses the defaults of the settings
PICTURE_NOT_SHOWN = ("\n\n[adw] The provider of this model cannot be shown pictures: only the description above reached "
                     "you. Judge from it, and say in your result that you did not see the picture itself.")


class ToolLoopGuard:
    """Stops an agent from spending its turn on calls that cannot tell it anything new.

    - The same call (tool and arguments) made more than ``repeat_limit`` times since the last file change is
      answered with an error instead of being run again: its result cannot differ.
    - An agent that can write files and has made ``idle_limit`` calls in a row without changing one gets a note
      appended to the result (and again every ``_IDLE_NOTE_EVERY`` calls): explore less, change or submit.
    A successful file change resets both counters (re-running the tests after an edit is not a repeat)."""

    def __init__(self, repeat_limit: int, idle_limit: int, writable: bool):
        self.repeat_limit = repeat_limit
        self.idle_limit = idle_limit if writable else 0
        self.counts: Counter[str] = Counter()
        self.idle = 0
        self.blocked = 0

    def reset(self) -> None:
        """Forget every call seen so far: the agent starts over without the earlier results (a new session)."""
        self.counts.clear()
        self.idle = 0
        self.blocked = 0

    def block(self, name: str, args: dict[str, Any]) -> str | None:
        """The error to return instead of running the call, or None to run it."""
        if not self.repeat_limit or name == _SUBMIT:
            return None
        key = name + "\0" + json.dumps(args, sort_keys=True, default=str)
        self.counts[key] += 1
        if self.counts[key] <= self.repeat_limit:
            return None
        self.blocked += 1
        return (f"error: this exact `{name}` call was already made {self.counts[key] - 1} times in this turn and "
                "nothing changed in between, so its result is the same. Use the earlier result, take a "
                f"different step, or finish with `{_SUBMIT}`.")

    def note(self, name: str, is_error: bool) -> str:
        """Text appended to the call's result ("" for none)."""
        if name in _MUTATING_TOOLS and not is_error:
            self.counts.clear()
            self.idle = 0
            return ""
        self.idle += 1
        if self.idle_limit and self.idle >= self.idle_limit and (self.idle - self.idle_limit) % _IDLE_NOTE_EVERY == 0:
            return (f"\n\n[adw] {self.idle} calls in a row without changing a file. Stop exploring: make the "
                    f"change you were asked for, or call `{_SUBMIT}` and say what blocks you.")
        return ""


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve ``$ref``/``$defs`` so every provider accepts the schema."""
    defs = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                merged = {**walk(defs[name]), **{k: v for k, v in node.items() if k != "$ref"}}
                return merged
            return {k: walk(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


class AgentExecutor:
    def __init__(self, providers: dict[str, LLMProvider | AgentLoopProvider], catalog: ModelCatalog,
                 max_turns: int = _WORKFLOW_DEFAULTS.max_agent_turns,
                 max_parallel: int = _WORKFLOW_DEFAULTS.max_parallel_llm,
                 retry_delays: tuple[float, ...] = _RETRY_DELAYS, trace: TraceWriter | None = None, *,
                 tool_repeat_limit: int = _WORKFLOW_DEFAULTS.tool_repeat_limit,
                 tool_idle_limit: int = _WORKFLOW_DEFAULTS.tool_idle_limit, max_retry_wait: float = _MAX_RETRY_WAIT):
        self.providers = providers
        self.catalog = catalog
        self.max_turns = max_turns
        self.retry_delays = retry_delays
        self.trace = trace
        self.tool_repeat_limit = tool_repeat_limit
        self.tool_idle_limit = tool_idle_limit
        self.max_retry_wait = max_retry_wait  # a provider's own retry hint above this is the runtime's wait
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._max_parallel = max_parallel

    def _guard(self, toolbox: ToolBox | None) -> ToolLoopGuard:
        names = toolbox.names() if toolbox else []
        return ToolLoopGuard(self.tool_repeat_limit, self.tool_idle_limit, bool(_MUTATING_TOOLS & set(names)))

    def _sem(self, provider: str) -> asyncio.Semaphore:
        if provider not in self._sems:
            self._sems[provider] = asyncio.Semaphore(self._max_parallel)
        return self._sems[provider]

    async def run(self, *, agent: str, model: str, system: str, prompt: str, output: type[T],
                  toolbox: ToolBox | None = None, effort: str | None = None, check: Check | None = None,
                  metadata: dict[str, str] | None = None) -> tuple[T, Usage]:
        info = self.catalog.get(model)
        provider = self.providers.get(info.provider)
        if provider is None:
            raise AgentError(f"provider {info.provider!r} for model {model} is not configured")
        submit_spec = ToolSpec(_SUBMIT, "Submit the final result of this turn. Call exactly once when done.",
                               inline_refs(output.model_json_schema()))
        effort = effort if info.supports_effort else None
        meta = metadata or {}
        loop = isinstance(provider, AgentLoopProvider)
        tr = (self.trace.turn(meta.get("run"), agent, turn=meta.get("turn"), work_item=meta.get("work_item"),
                              model=model, provider=info.provider, effort=effort, system_sha256=system_digest(system),
                              system_chars=len(system), prompt=prompt,
                              tools=(toolbox.names() if toolbox else []) + [_SUBMIT], loop="agent" if loop else "turn")
              if self.trace is not None else NULL_TURN)
        if isinstance(provider, AgentLoopProvider):
            return await self._run_loop(agent, model, info, provider, system, prompt, output, toolbox, effort,
                                        check, submit_spec, tr)
        tools = (toolbox.specs() if toolbox else []) + [submit_spec]
        messages: list[ChatMessage] = [ChatMessage(role="user", content=prompt)]
        usage = Usage(model=model)
        guard = self._guard(toolbox)
        try:
            for step in range(self.max_turns):
                request = CompletionRequest(model=model, system=system, messages=messages, tools=tools,
                                            effort=effort, metadata=meta)
                started = time.monotonic()
                completion = await self._complete(info.provider, provider, request, tr)
                spent = _spent(info, model, completion.usage)
                usage = usage + spent
                tr.completion(step, completion, spent.usd, int((time.monotonic() - started) * 1000))
                messages.append(ChatMessage(role="assistant", content=completion.text,
                                            tool_calls=completion.tool_calls, raw=completion.raw))
                if not completion.tool_calls:
                    messages.append(ChatMessage(role="user", content=(
                        f"Finish this turn by calling the `{_SUBMIT}` tool with the required fields.")))
                    continue
                results: list[ChatMessage] = []
                final: T | None = None
                for call in completion.tool_calls:
                    started = time.monotonic()
                    if call.name == _SUBMIT:
                        candidate, problem = await _validate_submission(output, check, call.arguments)
                        if candidate is not None:
                            final = candidate
                        text, is_error = (f"error: {problem}", True) if candidate is None else ("accepted", False)
                    else:
                        text, is_error = await guarded_call(guard, toolbox, call.name, call.arguments)
                        if pictures_of(text) and not provider.shows_pictures:
                            text = str(text) + PICTURE_NOT_SHOWN
                    tr.tool(step, call.id, call.name, call.arguments, text, is_error,
                            int((time.monotonic() - started) * 1000))
                    results.append(ChatMessage(role="tool", tool_call_id=call.id, tool_name=call.name, content=text,
                                               is_error=is_error))
                if final is not None:
                    tr.end(OUTCOME_SUBMITTED, usage)
                    return final, usage
                messages.extend(results)
                if guard.blocked >= _LOOP_ABORT_BLOCKS:
                    raise TurnLimitReached(f"{agent} kept repeating the same tool call; the turn was ended "
                                           f"after {step + 1} steps without a submission")
            raise TurnLimitReached(f"{agent} did not submit a valid result within {self.max_turns} turns")
        except ProviderUnavailable as exc:
            exc.usage = usage
            exc.model = exc.model or model
            tr.end(OUTCOME_PROVIDER_UNAVAILABLE, usage, error=str(exc))
            raise
        except TurnLimitReached as exc:
            exc.usage = usage
            tr.end(OUTCOME_TURN_LIMIT, usage, error=str(exc))
            raise
        except ProviderExhaustedError as exc:
            tr.end(OUTCOME_PROVIDER_EXHAUSTED, usage, error=str(exc))
            raise ProviderExhausted(f"{agent}: {exc}", info.provider, model, exc.scope, usage=usage) from exc
        except AgentError as exc:
            exc.usage = usage
            tr.end(OUTCOME_ERROR, usage, error=str(exc))
            raise
        except UsageLimitError as exc:  # same contract as _run_loop: the runtime pauses the provider until resets_at
            tr.end(OUTCOME_USAGE_LIMIT, usage, error=str(exc))
            raise UsageLimitReached(f"{agent}: {exc}", exc.resets_at, usage=usage, provider=info.provider) from exc
        except Exception as exc:  # noqa: BLE001 - any provider failure ends the turn with its spend attached
            tr.end(OUTCOME_ERROR, usage, error=str(exc))
            raise AgentError(f"{agent} failed: {exc}", usage=usage) from exc

    async def _run_loop(self, agent: str, model: str, info: ModelInfo, provider: AgentLoopProvider, system: str,
                        prompt: str, output: type[T], toolbox: ToolBox | None, effort: str | None,
                        check: Check | None, submit_spec: ToolSpec, tr: TurnTrace = NULL_TURN) -> tuple[T, Usage]:
        """Same contract as the turn loop for a provider that runs the tool loop itself: the tools and
        the validated ``submit`` are handed over as callbacks, spend is accounted even on failure."""
        final: list[T] = []
        calls = 0
        guard = self._guard(toolbox)

        def traced(name: str, fn: Callable[[dict[str, Any]], Awaitable[tuple[str, bool]]]):
            async def call(args: dict[str, Any]) -> tuple[str, bool]:
                nonlocal calls
                calls += 1
                step, started = calls, time.monotonic()
                text, is_error = await fn(args)
                tr.tool(step, None, name, args, text, is_error, int((time.monotonic() - started) * 1000))
                return text, is_error
            return call

        async def submit(args: dict[str, Any]) -> tuple[str, bool]:
            candidate, problem = await _validate_submission(output, check, args)
            if candidate is None:
                return f"error: {problem}", True
            final[:] = [candidate]
            return "accepted; this turn is complete, stop now", False

        def handler(spec: ToolSpec) -> ToolHandler:
            async def call(args: dict[str, Any]) -> tuple[str, bool]:
                return await guarded_call(guard, toolbox, spec.name, args)
            return ToolHandler(spec, traced(spec.name, call))

        handlers = [handler(spec) for spec in (toolbox.specs() if toolbox else [])]
        handlers.append(ToolHandler(submit_spec, traced(_SUBMIT, submit)))
        usage = Usage(model=model)

        def spend(exc_or_outcome: LLMError | AgentLoopOutcome) -> None:
            nonlocal usage
            if exc_or_outcome.usage is not None:
                usage = usage + _spent(info, model, exc_or_outcome.usage, exc_or_outcome.usd,
                                       subscription=provider.subscription)

        attempt = 0
        while not final:
            # each attempt is a new session that starts from the prompt and has none of the earlier tool results;
            # counting its first calls as repeats would refuse it results it never received
            guard.reset()
            try:
                async with self._sem(info.provider):
                    outcome = await provider.run_agent(model=model, system=system, prompt=prompt, handlers=handlers,
                                                       effort=effort, max_turns=self.max_turns, done=lambda: bool(final))
                spend(outcome)
                break
            except UsageLimitError as exc:
                spend(exc)
                if final:  # the result was accepted before the limit hit: keep it
                    break
                tr.end(OUTCOME_USAGE_LIMIT, usage, error=str(exc))
                raise UsageLimitReached(f"{agent}: {exc}", exc.resets_at, usage=usage, provider=info.provider) from exc
            except TransientLLMError as exc:
                spend(exc)  # before the retry decision: a failed attempt's tokens count even when we give up
                if final:
                    break
                try:
                    delay = self._retry_delay(attempt, info.provider, exc, tr, model)
                except ProviderUnavailable as failure:
                    failure.usage = usage
                    tr.end(OUTCOME_PROVIDER_UNAVAILABLE, usage, error=str(failure))
                    raise
                attempt += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except ProviderExhaustedError as exc:
                spend(exc)
                if final:
                    break
                tr.end(OUTCOME_PROVIDER_EXHAUSTED, usage, error=str(exc))
                raise ProviderExhausted(f"{agent}: {exc}", info.provider, model, exc.scope, usage=usage) from exc
            except TurnLimitError as exc:
                spend(exc)
                if final:
                    break
                tr.end(OUTCOME_TURN_LIMIT, usage, error=str(exc))
                raise TurnLimitReached(f"{agent} did not submit a valid result within {self.max_turns} turns "
                                       f"({exc})", usage=usage) from exc
            except LLMError as exc:
                spend(exc)
                tr.end(OUTCOME_ERROR, usage, error=str(exc))
                raise AgentError(f"{agent} failed: {exc}", usage=usage) from exc
            except Exception as exc:  # noqa: BLE001 - any provider failure ends the turn with its spend attached
                tr.end(OUTCOME_ERROR, usage, error=str(exc))
                raise AgentError(f"{agent} failed: {exc}", usage=usage) from exc
        if not final:
            tr.end(OUTCOME_ERROR, usage, error="no valid result submitted")
            raise AgentError(f"{agent} did not submit a valid result", usage=usage)
        tr.end(OUTCOME_SUBMITTED, usage)
        return final[0], usage

    async def _complete(self, provider_name: str, provider: LLMProvider, request: CompletionRequest,
                        tr: TurnTrace = NULL_TURN) -> Completion:
        attempt = 0
        while True:
            try:
                async with self._sem(provider_name):
                    return await provider.complete(request)
            except TransientLLMError as exc:
                delay = self._retry_delay(attempt, provider_name, exc, tr, request.model)
                attempt += 1
                await asyncio.sleep(delay)

    def _retry_delay(self, attempt: int, provider_name: str, exc: TransientLLMError, tr: TurnTrace = NULL_TURN,
                     model: str | None = None) -> float:
        """Seconds to wait before retry number ``attempt + 1``; ``ProviderUnavailable`` once ``retry_delays``
        is spent (the runtime then parks the provider for a cooldown instead of retrying at once), and at once
        when the provider itself named a wait above ``max_retry_wait``: retrying a quota that resets in hours
        every few seconds only burns the attempts. A shorter hint stretches the delay to what was asked."""
        hint = getattr(exc, "retry_after", None)
        if hint is not None and hint > self.max_retry_wait:
            raise ProviderUnavailable(f"provider {provider_name} asked to retry in {hint:.0f}s: {exc}",
                                      provider_name, model=model, retry_after=hint) from exc
        if attempt >= len(self.retry_delays):
            raise ProviderUnavailable(f"provider {provider_name} kept failing: {exc}", provider_name, model=model,
                                      retry_after=hint) from exc
        delay = max(self.retry_delays[attempt], hint or 0.0)
        log.warning("transient LLM error from %s (%s); retry %d/%d in %ss", provider_name, exc, attempt + 1,
                    len(self.retry_delays), delay)
        tr.retry(provider_name, attempt + 1, delay, str(exc))
        return delay


def _spent(info: ModelInfo, model: str, tokens: TokenUsage, usd: float | None = None, *,
           subscription: bool = False) -> Usage:
    """What one provider call adds to the usage of a turn. ``usd`` is the cost the provider reported; without it
    the tokens are priced with the catalog. ``subscription`` says the call ran on a subscription login: its cost
    is booked as the part nobody is billed, which the run budget leaves out."""
    if usd is None:
        usd = info.cost(tokens.input_tokens, tokens.output_tokens, tokens.cache_write_tokens, tokens.cache_read_tokens)
    return Usage(model=model, input_tokens=tokens.total_input, output_tokens=tokens.output_tokens, usd=usd,
                 subscription_usd=usd if subscription else 0.0)


_TOOL_ERRORS = (ToolDenied, TypeError, ValueError, OSError)  # a tool failure the model gets back as an error result


async def _validate_submission(output: type[T], check: Check | None, args: dict[str, Any]) -> tuple[T | None, str]:
    """Validate a ``submit`` call against the turn's output model and optional semantic ``check``.
    Returns ``(candidate, "")`` when accepted, ``(None, problem)`` otherwise (the problem is shown to the model)."""
    try:
        candidate = output.model_validate(args)
        problem = await check(candidate) if check else None
    except ValidationError as exc:
        return None, f"invalid submission: {exc.errors(include_url=False)}"
    return (None, problem) if problem else (candidate, "")


async def _call_tool(toolbox: ToolBox | None, name: str, args: dict[str, Any]) -> tuple[str, bool]:
    """Run one tool call for the model; returns ``(text, is_error)`` and never raises for a tool failure."""
    try:
        if toolbox is None:
            raise ToolDenied(f"tool {name!r} is not available")
        if INVALID_JSON in args:
            raise ValueError("tool arguments were not valid JSON")
        return await toolbox.call(name, args), False
    except _TOOL_ERRORS as exc:
        return f"error: {exc}", True



async def guarded_call(guard: ToolLoopGuard, toolbox: ToolBox | None, name: str, args: dict[str, Any]
                       ) -> tuple[str, bool]:
    """``_call_tool`` behind the turn's ``ToolLoopGuard``."""
    blocked = guard.block(name, args)
    if blocked is not None:
        return blocked, True
    text, is_error = await _call_tool(toolbox, name, args)
    return keep_pictures(text, text + guard.note(name, is_error)), is_error

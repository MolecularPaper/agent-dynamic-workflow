"""Provider-neutral agent loop.

The agent works with its tools and must finish by calling the terminal ``submit``
tool whose input schema is the turn's pydantic output model. Invalid submissions
are returned as tool errors so the model can correct them.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from adw.domain.envelope import Usage
from adw.llm.base import (
    INVALID_JSON,
    AgentLoopOutcome,
    AgentLoopProvider,
    ChatMessage,
    Completion,
    CompletionRequest,
    LLMError,
    LLMProvider,
    ToolHandler,
    ToolSpec,
    TransientLLMError,
    UsageLimitError,
)
from adw.llm.catalog import ModelCatalog, ModelInfo
from adw.tools.base import ToolBox, ToolDenied

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)
SUBMIT = "submit"
Check = Callable[[Any], Awaitable[str | None]]


class AgentError(RuntimeError):
    """A turn failed; ``usage`` carries what was spent before the failure so it still reaches the ledger."""

    def __init__(self, message: str, usage: Usage | None = None):
        super().__init__(message)
        self.usage = usage


class UsageLimitReached(AgentError):
    """The model plan's usage limit is exhausted (e.g. a Claude subscription); retry after ``resets_at``."""

    def __init__(self, message: str, resets_at: float | None, usage: Usage | None = None):
        super().__init__(message, usage)
        self.resets_at = resets_at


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
    def __init__(self, providers: dict[str, LLMProvider | AgentLoopProvider], catalog: ModelCatalog, max_turns: int = 40,
                 max_parallel: int = 8, retry_delays: tuple[float, ...] = (2, 4, 8, 16)):
        self.providers = providers
        self.catalog = catalog
        self.max_turns = max_turns
        self.retry_delays = retry_delays
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._max_parallel = max_parallel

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
        submit_spec = ToolSpec(SUBMIT, "Submit the final result of this turn. Call exactly once when done.",
                               inline_refs(output.model_json_schema()))
        effort = effort if info.supports_effort else None
        if isinstance(provider, AgentLoopProvider):
            return await self._run_loop(agent, model, info, provider, system, prompt, output, toolbox, effort,
                                        check, submit_spec)
        tools = (toolbox.specs() if toolbox else []) + [submit_spec]
        messages: list[ChatMessage] = [ChatMessage(role="user", content=prompt)]
        usage = Usage(model=model)
        try:
            for _ in range(self.max_turns):
                request = CompletionRequest(model=model, system=system, messages=messages, tools=tools,
                                            effort=effort, metadata=metadata or {})
                completion = await self._complete(info.provider, provider, request)
                u = completion.usage
                usage = usage + Usage(model=model, input_tokens=u.total_input,
                                      output_tokens=completion.usage.output_tokens,
                                      usd=info.cost(u.input_tokens, u.output_tokens, u.cache_write_tokens, u.cache_read_tokens))
                messages.append(ChatMessage(role="assistant", content=completion.text,
                                            tool_calls=completion.tool_calls, raw=completion.raw))
                if not completion.tool_calls:
                    messages.append(ChatMessage(role="user", content=(
                        f"Finish this turn by calling the `{SUBMIT}` tool with the required fields.")))
                    continue
                results: list[ChatMessage] = []
                final: T | None = None
                for call in completion.tool_calls:
                    if call.name == SUBMIT:
                        candidate, problem = await validate_submission(output, check, call.arguments)
                        if candidate is not None:
                            final = candidate
                        text, is_error = (f"error: {problem}", True) if candidate is None else ("accepted", False)
                    else:
                        text, is_error = await call_tool(toolbox, call.name, call.arguments)
                    results.append(ChatMessage(role="tool", tool_call_id=call.id, tool_name=call.name, content=text,
                                               is_error=is_error))
                if final is not None:
                    return final, usage
                messages.extend(results)
            raise AgentError(f"{agent} did not submit a valid result within {self.max_turns} turns")
        except AgentError as exc:
            exc.usage = usage
            raise
        except UsageLimitError as exc:  # same contract as _run_loop: the runtime pauses until resets_at
            raise UsageLimitReached(f"{agent}: {exc}", exc.resets_at, usage=usage) from exc
        except Exception as exc:  # noqa: BLE001 - any provider failure ends the turn with its spend attached
            raise AgentError(f"{agent} failed: {exc}", usage=usage) from exc

    async def _run_loop(self, agent: str, model: str, info: ModelInfo, provider: AgentLoopProvider, system: str,
                        prompt: str, output: type[T], toolbox: ToolBox | None, effort: str | None,
                        check: Check | None, submit_spec: ToolSpec) -> tuple[T, Usage]:
        """Same contract as the turn loop for a provider that runs the tool loop itself: the tools and
        the validated ``submit`` are handed over as callbacks, spend is accounted even on failure."""
        final: list[T] = []

        async def submit(args: dict[str, Any]) -> tuple[str, bool]:
            candidate, problem = await validate_submission(output, check, args)
            if candidate is None:
                return f"error: {problem}", True
            final[:] = [candidate]
            return "accepted; this turn is complete, stop now", False

        def handler(spec: ToolSpec) -> ToolHandler:
            async def call(args: dict[str, Any]) -> tuple[str, bool]:
                return await call_tool(toolbox, spec.name, args)
            return ToolHandler(spec, call)

        handlers = [handler(spec) for spec in (toolbox.specs() if toolbox else [])] + [ToolHandler(submit_spec, submit)]
        usage = Usage(model=model)

        def spend(exc_or_outcome: LLMError | AgentLoopOutcome) -> None:
            nonlocal usage
            tokens, usd = exc_or_outcome.usage, exc_or_outcome.usd
            if tokens is None:
                return
            cost = usd if usd is not None else info.cost(tokens.input_tokens, tokens.output_tokens,
                                                         tokens.cache_write_tokens, tokens.cache_read_tokens)
            usage = usage + Usage(model=model, input_tokens=tokens.total_input, output_tokens=tokens.output_tokens,
                                  usd=cost)

        attempt = 0
        while not final:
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
                raise UsageLimitReached(f"{agent}: {exc}", exc.resets_at, usage=usage) from exc
            except TransientLLMError as exc:
                spend(exc)  # before the retry decision: a failed attempt's tokens count even when we give up
                if final:
                    break
                try:
                    delay = self._retry_delay(attempt, info.provider, exc)
                except AgentError as failure:
                    failure.usage = usage
                    raise
                attempt += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except LLMError as exc:
                spend(exc)
                raise AgentError(f"{agent} failed: {exc}", usage=usage) from exc
            except Exception as exc:  # noqa: BLE001 - any provider failure ends the turn with its spend attached
                raise AgentError(f"{agent} failed: {exc}", usage=usage) from exc
        if not final:
            raise AgentError(f"{agent} did not submit a valid result", usage=usage)
        return final[0], usage

    async def _complete(self, provider_name: str, provider: LLMProvider, request: CompletionRequest) -> Completion:
        attempt = 0
        while True:
            try:
                async with self._sem(provider_name):
                    return await provider.complete(request)
            except TransientLLMError as exc:
                delay = self._retry_delay(attempt, provider_name, exc)
                attempt += 1
                await asyncio.sleep(delay)

    def _retry_delay(self, attempt: int, provider_name: str, exc: TransientLLMError) -> float:
        """Seconds to wait before retry number ``attempt + 1``; ``AgentError`` once ``retry_delays`` is spent."""
        if attempt >= len(self.retry_delays):
            raise AgentError(f"provider {provider_name} kept failing: {exc}") from exc
        delay = self.retry_delays[attempt]
        log.warning("transient LLM error from %s (%s); retry %d/%d in %ss", provider_name, exc, attempt + 1,
                    len(self.retry_delays), delay)
        return delay


TOOL_ERRORS = (ToolDenied, TypeError, ValueError, OSError)  # a tool failure the model gets back as an error result


async def validate_submission(output: type[T], check: Check | None, args: dict[str, Any]) -> tuple[T | None, str]:
    """Validate a ``submit`` call against the turn's output model and optional semantic ``check``.
    Returns ``(candidate, "")`` when accepted, ``(None, problem)`` otherwise (the problem is shown to the model)."""
    try:
        candidate = output.model_validate(args)
        problem = await check(candidate) if check else None
    except ValidationError as exc:
        return None, f"invalid submission: {exc.errors(include_url=False)}"
    return (None, problem) if problem else (candidate, "")


async def call_tool(toolbox: ToolBox | None, name: str, args: dict[str, Any]) -> tuple[str, bool]:
    """Run one tool call for the model; returns ``(text, is_error)`` and never raises for a tool failure."""
    try:
        if toolbox is None:
            raise ToolDenied(f"tool {name!r} is not available")
        if INVALID_JSON in args:
            raise ValueError("tool arguments were not valid JSON")
        return await toolbox.call(name, args), False
    except TOOL_ERRORS as exc:
        return f"error: {exc}", True

def dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)

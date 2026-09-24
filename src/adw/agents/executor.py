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
from adw.llm.base import ChatMessage, CompletionRequest, LLMProvider, ToolSpec, TransientLLMError
from adw.llm.catalog import ModelCatalog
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
    def __init__(self, providers: dict[str, LLMProvider], catalog: ModelCatalog, max_turns: int = 40,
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
        tools = (toolbox.specs() if toolbox else []) + [submit_spec]
        messages: list[ChatMessage] = [ChatMessage(role="user", content=prompt)]
        usage = Usage(model=model)
        effort = effort if info.supports_effort else None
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
                        try:
                            candidate = output.model_validate(call.arguments)
                            problem = await check(candidate) if check else None
                        except ValidationError as exc:
                            candidate, problem = None, f"invalid submission: {exc.errors(include_url=False)}"
                        if problem:
                            results.append(ChatMessage(role="tool", tool_call_id=call.id, tool_name=call.name,
                                                       content=f"error: {problem}", is_error=True))
                        else:
                            final = candidate
                            results.append(ChatMessage(role="tool", tool_call_id=call.id, tool_name=call.name,
                                                       content="accepted"))
                        continue
                    try:
                        if toolbox is None:
                            raise ToolDenied(f"tool {call.name!r} is not available")
                        if "__invalid_json__" in call.arguments:
                            raise ValueError("tool arguments were not valid JSON")
                        text = await toolbox.call(call.name, call.arguments)
                        results.append(ChatMessage(role="tool", tool_call_id=call.id, tool_name=call.name, content=text))
                    except (ToolDenied, TypeError, ValueError, OSError) as exc:
                        results.append(ChatMessage(role="tool", tool_call_id=call.id, tool_name=call.name,
                                                   content=f"error: {exc}", is_error=True))
                if final is not None:
                    return final, usage
                messages.extend(results)
            raise AgentError(f"{agent} did not submit a valid result within {self.max_turns} turns")
        except AgentError as exc:
            exc.usage = usage
            raise
        except Exception as exc:
            raise AgentError(f"{agent} failed: {exc}", usage=usage) from exc

    async def _complete(self, provider_name: str, provider: LLMProvider, request: CompletionRequest):
        attempt = 0
        while True:
            try:
                async with self._sem(provider_name):
                    return await provider.complete(request)
            except TransientLLMError as exc:
                if attempt >= len(self.retry_delays):
                    raise AgentError(f"provider {provider_name} kept failing: {exc}") from exc
                delay = self.retry_delays[attempt]
                attempt += 1
                log.warning("transient LLM error (%s); retrying in %ss", exc, delay)
                await asyncio.sleep(delay)


def dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)

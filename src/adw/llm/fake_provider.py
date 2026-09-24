"""Scripted provider for tests and offline demos.

A responder receives the request (with ``metadata`` = agent/turn/work_item) and
the number of assistant turns already taken in this conversation, and returns
the tool calls the "model" makes.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from typing import Any

from adw.llm.base import Completion, CompletionRequest, LLMProvider, TokenUsage, ToolCall

Responder = Callable[[CompletionRequest, int], list[tuple[str, dict[str, Any]]] | str]


class FakeProvider(LLMProvider):
    def __init__(self, responder: Responder, name: str = "fake"):
        self.name = name
        self.responder = responder
        self.calls: list[CompletionRequest] = []
        self._ids = itertools.count(1)

    async def complete(self, request: CompletionRequest) -> Completion:
        self.calls.append(request)
        step = sum(1 for m in request.messages if m.role == "assistant")
        result = self.responder(request, step)
        if isinstance(result, str):
            return Completion(text=result, tool_calls=[], stop_reason="end_turn", usage=TokenUsage(100, 20),
                              model=request.model)
        calls = [ToolCall(id=f"fc{next(self._ids)}", name=n, arguments=a) for n, a in result]
        return Completion(text="", tool_calls=calls, stop_reason="tool_use", usage=TokenUsage(1000, 200),
                          model=request.model)

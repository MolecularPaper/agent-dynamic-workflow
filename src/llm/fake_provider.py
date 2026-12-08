"""Scripted provider for tests and offline demos.

A responder receives the request (with ``metadata`` = agent/turn/work_item) and
the number of assistant turns already taken in this conversation, and returns
the tool calls the "model" makes.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from typing import Any

from src.llm.base import (
    STOP_END_TURN,
    STOP_TOOL_USE,
    Completion,
    CompletionRequest,
    LLMProvider,
    TokenUsage,
    ToolCall,
)

Responder = Callable[[CompletionRequest, int], list[tuple[str, dict[str, Any]]] | str]
FAKE_PROVIDER = "fake"  # default provider name; the router waives its Claude rule where this provider is available
_TEXT_TURN_TOKENS = (100, 20)  # (input, output) tokens booked for a scripted text turn
_TOOL_TURN_TOKENS = (1000, 200)  # (input, output) tokens booked for a scripted tool-call turn


class FakeProvider(LLMProvider):
    def __init__(self, responder: Responder, name: str = FAKE_PROVIDER):
        self.name = name
        self.responder = responder
        self.calls: list[CompletionRequest] = []
        self._ids = itertools.count(1)

    async def complete(self, request: CompletionRequest) -> Completion:
        self.calls.append(request)
        step = sum(1 for m in request.messages if m.role == "assistant")
        result = self.responder(request, step)
        if isinstance(result, str):
            return Completion(text=result, tool_calls=[], stop_reason=STOP_END_TURN,
                              usage=TokenUsage(*_TEXT_TURN_TOKENS), model=request.model)
        calls = [ToolCall(id=f"fc{next(self._ids)}", name=n, arguments=a) for n, a in result]
        return Completion(text="", tool_calls=calls, stop_reason=STOP_TOOL_USE,
                          usage=TokenUsage(*_TOOL_TURN_TOKENS), model=request.model)

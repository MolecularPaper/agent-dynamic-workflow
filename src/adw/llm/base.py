"""Provider-neutral LLM types.

The executor speaks only these types; each provider adapter translates them to
its own wire format. Assistant turns keep the provider-native content in
``raw`` so it can be sent back unchanged (required for Claude thinking blocks).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class ChatMessage:
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None
    is_error: bool = False
    raw: Any = None  # provider-native assistant content


@dataclass
class TokenUsage:
    input_tokens: int = 0  # uncached input tokens
    output_tokens: int = 0
    cache_write_tokens: int = 0  # Anthropic cache_creation_input_tokens
    cache_read_tokens: int = 0  # Anthropic cache_read_input_tokens

    @property
    def total_input(self) -> int:
        return self.input_tokens + self.cache_write_tokens + self.cache_read_tokens


@dataclass
class Completion:
    text: str
    tool_calls: list[ToolCall]
    stop_reason: str
    usage: TokenUsage
    raw: Any = None
    model: str = ""


@dataclass
class CompletionRequest:
    model: str
    system: str
    messages: list[ChatMessage]
    tools: list[ToolSpec]
    max_tokens: int = 16_000
    effort: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)  # used by FakeProvider/logging only


class LLMError(RuntimeError):
    pass


class TransientLLMError(LLMError):
    """Rate limits, overloads, network errors: safe to retry."""


class RefusalError(LLMError):
    """The model (or its safety classifiers) declined the request."""


class LLMProvider(ABC):
    name: str

    @abstractmethod
    async def complete(self, request: CompletionRequest) -> Completion: ...

    async def list_models(self) -> list[str]:
        return []

"""Provider-neutral LLM types.

The executor speaks only these types; each provider adapter translates them to
its own wire format. Assistant turns keep the provider-native content in
``raw`` so it can be sent back unchanged (required for Claude thinking blocks).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


# Key a provider puts in ``ToolCall.arguments`` (with the raw text as value) when the model's arguments were
# not valid JSON; the executor turns it into a tool error the model can correct (I-10).
INVALID_JSON = "__invalid_json__"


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
    """A provider failure. ``usage``/``usd`` carry the spend made before the failure when the provider
    knows it (an agent-loop provider that already ran turns), so the executor can account for it."""

    def __init__(self, message: str, *, usage: TokenUsage | None = None, usd: float | None = None):
        super().__init__(message)
        self.usage = usage
        self.usd = usd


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


class UsageLimitError(LLMError):
    """The provider's plan limit (e.g. a Claude subscription) is exhausted until ``resets_at``
    (epoch seconds; None when the provider did not say)."""

    def __init__(self, message: str, resets_at: float | None = None, *, usage: TokenUsage | None = None,
                 usd: float | None = None):
        super().__init__(message, usage=usage, usd=usd)
        self.resets_at = resets_at


@dataclass
class ToolHandler:
    """A tool offered to a loop-running provider; ``call`` returns (text, is_error)."""

    spec: ToolSpec
    call: Callable[[dict[str, Any]], Awaitable[tuple[str, bool]]]


@dataclass
class AgentLoopOutcome:
    usage: TokenUsage
    usd: float | None = None  # provider-reported cost; None to price the tokens with the catalog


class AgentLoopProvider(ABC):
    """A provider that runs the whole tool loop itself (Claude Code through the Agent SDK) instead of
    answering one completion at a time. Errors carry the spend so far as ``LLMError.usage``/``usd``."""

    name: str

    @abstractmethod
    async def run_agent(self, *, model: str, system: str, prompt: str, handlers: list[ToolHandler],
                        effort: str | None, max_turns: int, done: Callable[[], bool]) -> AgentLoopOutcome: ...

    async def list_models(self) -> list[str]:
        raise LLMError(f"{self.name} cannot list models; add them to the catalog by hand")

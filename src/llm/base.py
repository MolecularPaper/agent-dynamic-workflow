"""Provider-neutral LLM types.

The executor speaks only these types; each provider adapter translates them to
its own wire format. Assistant turns keep the provider-native content in
``raw`` so it can be sent back unchanged (required for Claude thinking blocks).
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, Final, Literal


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class Picture:
    """An image a tool hands to the model: the encoded file and its media type (``image/png``, ...)."""

    media_type: str
    data: bytes


class ToolOutput(str):
    """The text of a tool result with the pictures that belong to it.

    It is a ``str``: the guard, the trace and every provider that knows only text keep working on it. A provider
    that can show its model a picture reads ``pictures_of(text)`` and sends them along; for the others the
    executor says in the text that the picture did not reach the model."""

    pictures: tuple[Picture, ...]

    def __new__(cls, text: str, pictures: list[Picture] | tuple[Picture, ...] = ()) -> ToolOutput:
        made = super().__new__(cls, text)
        made.pictures = tuple(pictures)
        return made


def pictures_of(text: str) -> tuple[Picture, ...]:
    return getattr(text, "pictures", ())


def keep_pictures(source: str, text: str) -> str:
    """``text`` with the pictures of ``source``: a result that was cut or annotated is a new string."""
    return ToolOutput(text, pictures_of(source)) if pictures_of(source) else text


# ``models.providers.<name>.kind`` of the configuration: which adapter serves the provider entry.
KIND_ANTHROPIC: Final = "anthropic"
KIND_CLAUDE_CODE: Final = "claude_code"  # Claude through the login of the Claude Code CLI
KIND_CODEX: Final = "codex"  # the models of the Codex CLI through its login
KIND_ANTIGRAVITY: Final = "antigravity"  # the models of the Antigravity CLI through its login
KIND_OPENAI_COMPAT: Final = "openai_compat"
KIND_GEMINI: Final = "gemini"
KIND_FAKE: Final = "fake"  # the test double
# Kinds whose provider runs a CLI that is logged in on this machine: such an entry reads no API key variable.
CLI_LOGIN_KINDS: Final = frozenset({KIND_CLAUDE_CODE, KIND_CODEX, KIND_ANTIGRAVITY})
# The provider entry the packaged catalog lists the Claude models under.
ANTHROPIC_PROVIDER: Final = "anthropic"
# Key a provider puts in ``ToolCall.arguments`` (with the raw text as value) when the model's arguments were
# not valid JSON; the executor turns it into a tool error the model can correct (I-10).
INVALID_JSON = "__invalid_json__"
# Text sent in place of an assistant turn that has neither text nor tool calls (the APIs reject empty content).
EMPTY_TURN_TEXT = "(no text)"
# ``Completion.stop_reason`` values. A request the model declined ends with STOP_REFUSAL in Claude's API; the
# other two are written by the adapters whose API names no stop reason of its own.
STOP_REFUSAL = "refusal"
STOP_END_TURN = "end_turn"
STOP_TOOL_USE = "tool_use"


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

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens,
                          self.cache_write_tokens + other.cache_write_tokens,
                          self.cache_read_tokens + other.cache_read_tokens)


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
    """Rate limits, overloads, network errors: safe to retry. ``retry_after`` (seconds) is the provider's own
    hint (a ``Retry-After`` header, Gemini's ``RetryInfo``) when it gave one: a quota that resets in hours must
    not be retried on a schedule of seconds."""

    def __init__(self, message: str, *, usage: TokenUsage | None = None, usd: float | None = None,
                 retry_after: float | None = None):
        super().__init__(message, usage=usage, usd=usd)
        self.retry_after = retry_after if retry_after is not None and retry_after > 0 else None


# ``ProviderExhaustedError.scope``: what is taken out of the routing.
_SCOPE_PROVIDER = "provider"
SCOPE_MODEL = "model"


class ProviderExhaustedError(LLMError):
    """The provider (``scope="provider"``) or one of its models (``scope="model"``) cannot serve this account
    at all: missing or rejected credentials, no permission, no credit left, a model the account may not use.
    Repeating the same call cannot succeed, so it is neither retried nor treated like an ordinary failure:
    the runtime takes the provider or model out of the routing and moves its agents to another model."""

    def __init__(self, message: str, *, scope: str = _SCOPE_PROVIDER, usage: TokenUsage | None = None,
                 usd: float | None = None):
        super().__init__(message, usage=usage, usd=usd)
        self.scope = scope


class TurnLimitError(LLMError):
    """An agent-loop provider stopped at its turn limit before a result was submitted."""


class RefusalError(LLMError):
    """The model (or its safety classifiers) declined the request."""


# API statuses a repeated call can clear on any provider: the request timed out, or conflicted with another one.
# Server errors (5xx, Anthropic's 529 "overloaded" among them) are retried as well: see ``is_retryable_status``.
_RETRYABLE_STATUSES = frozenset({HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.CONFLICT})
# The login or the key was rejected. What follows is the provider's own decision: leave the routing, or wait.
REJECTED_CREDENTIAL_STATUSES = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN})


def is_retryable_status(status: int, also: frozenset[int] = frozenset()) -> bool:
    """Whether a call that failed with this API status is retried: a server error, one of ``_RETRYABLE_STATUSES``,
    or a status the calling provider retries besides those (``also``)."""
    return status >= HTTPStatus.INTERNAL_SERVER_ERROR or status in _RETRYABLE_STATUSES or status in also


_RETRY_HINTS = (
    re.compile(r"retry[ _-]?delay['\"]?\s*[:=]\s*['\"]?([0-9]+(?:\.[0-9]+)?)s", re.IGNORECASE),
    re.compile(r"retry in ([0-9]+(?:\.[0-9]+)?)\s*s", re.IGNORECASE),
    re.compile(r"try again in ([0-9]+(?:\.[0-9]+)?)\s*s", re.IGNORECASE),
)


def retry_after_from_text(text: str) -> float | None:
    """The retry delay a provider wrote into an error message (``retryDelay: '34s'``, ``Please retry in
    34.5s``); None when it named none."""
    for pattern in _RETRY_HINTS:
        found = pattern.search(text)
        if found:
            return float(found.group(1))
    return None


def retry_after_from_headers(headers: Any) -> float | None:
    """Seconds from a ``Retry-After`` header (the delta-seconds form; an HTTP date is ignored)."""
    try:
        value = headers.get("retry-after") if headers is not None else None
        return float(value) if value is not None else None
    except (TypeError, ValueError, AttributeError):
        return None


class LLMProvider(ABC):
    name: str
    shows_pictures = False  # True where ``complete`` passes the pictures of a tool result on to the model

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
    """A tool offered to a loop-running provider; ``call`` returns (text, is_error). The text may carry
    pictures (``pictures_of``), which the provider passes on to the model."""

    spec: ToolSpec
    call: Callable[[dict[str, Any]], Awaitable[tuple[str, bool]]]


@dataclass
class AgentLoopOutcome:
    usage: TokenUsage
    usd: float | None = None  # provider-reported cost; None to price the tokens with the catalog


# What an agent-loop provider tells a session whose turn ended without a result, and how often it does so.
SUBMIT_NUDGE: Final = "Finish this turn by calling the `submit` tool with the required fields."
MAX_NUDGES: Final = 2


class AgentLoopProvider(ABC):
    """A provider that runs the whole tool loop itself (Claude Code through the Agent SDK) instead of
    answering one completion at a time. Errors carry the spend so far as ``LLMError.usage``/``usd``."""

    name: str

    @property
    def subscription(self) -> bool:
        """True while the sessions run on a subscription login and not on an API key: their cost is an estimate
        that nobody is billed, which the executor books apart (``Usage.subscription_usd``)."""
        return False

    @abstractmethod
    async def run_agent(self, *, model: str, system: str, prompt: str, handlers: list[ToolHandler],
                        effort: str | None, max_turns: int, done: Callable[[], bool]) -> AgentLoopOutcome: ...

    async def list_models(self) -> list[str]:
        raise LLMError(f"{self.name} cannot list models; add them to the catalog by hand")

"""Claude via the official ``anthropic`` SDK.

- Streaming with ``get_final_message()`` to avoid HTTP timeouts on long turns.
- Effort via ``output_config.effort``; thinking left at the model default (adaptive).
- ``tool_choice`` stays ``auto``: forced tool choice returns 400 on Claude Opus 5.5 / Fable 5.1.
- ``stop_reason == "refusal"`` is checked before reading content.
- Server-side refusal fallbacks (``fallbacks: "default"`` + beta ``server-side-fallback-2026-07-01``)
  are enabled for catalog models flagged ``server_fallbacks``.
"""

from __future__ import annotations

import base64
from http import HTTPStatus
from typing import Any

import anthropic

from adw.llm.base import (
    EMPTY_TURN_TEXT,
    SCOPE_MODEL,
    STOP_REFUSAL,
    ChatMessage,
    Completion,
    CompletionRequest,
    LLMProvider,
    ProviderExhaustedError,
    RefusalError,
    TokenUsage,
    ToolCall,
    TransientLLMError,
    is_retryable_status,
    pictures_of,
    retry_after_from_headers,
)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Retried besides the statuses every provider retries: a rate limit the SDK did not raise as ``RateLimitError``.
_ALSO_RETRYABLE = frozenset({HTTPStatus.TOO_MANY_REQUESTS})
_NO_CREDIT_TEXT = "credit balance is too low"  # in the message of the 400 that only a payment clears
# Content block types.
_TEXT = "text"
_TOOL_USE = "tool_use"
_FALLBACK = "fallback"


def _is(block: Any, block_type: str) -> bool:
    return getattr(block, "type", "") == block_type


def _to_wire(messages: list[ChatMessage]) -> list[dict[str, Any]]:
    wire: list[dict[str, Any]] = []
    pending_results: list[dict[str, Any]] = []

    def flush() -> None:
        if pending_results:
            wire.append({"role": "user", "content": list(pending_results)})
            pending_results.clear()

    for msg in messages:
        if msg.role == "tool":
            shown = [{"type": "image", "source": {"type": "base64", "media_type": p.media_type,
                                                  "data": base64.b64encode(p.data).decode("ascii")}}
                     for p in pictures_of(msg.content)]
            content: Any = [{"type": _TEXT, "text": str(msg.content)}, *shown] if shown else msg.content
            pending_results.append(
                {"type": "tool_result", "tool_use_id": msg.tool_call_id, "content": content, "is_error": msg.is_error}
            )
            continue
        flush()
        if msg.role == "assistant":
            content = msg.raw if msg.raw is not None else [{"type": _TEXT, "text": msg.content or EMPTY_TURN_TEXT}]
            wire.append({"role": "assistant", "content": content})
        else:
            wire.append({"role": "user", "content": msg.content})
    flush()
    return wire


def _strip_fallback_prefix(blocks: list[Any]) -> list[Any]:
    """After a mid-output fallback only text blocks before the last boundary are echoed back."""
    last = max((i for i, b in enumerate(blocks) if _is(b, _FALLBACK)), default=None)
    if last is None:
        return blocks
    before = [b for b in blocks[:last] if _is(b, _TEXT)]
    return before + blocks[last + 1 :]


class AnthropicProvider(LLMProvider):
    shows_pictures = True

    def __init__(self, api_key: str | None = None, fallback_models: frozenset[str] = frozenset(),
                 client: anthropic.AsyncAnthropic | None = None):
        self.name = "anthropic"
        self.client = client or anthropic.AsyncAnthropic(api_key=api_key)
        self.fallback_models = fallback_models

    async def complete(self, request: CompletionRequest) -> Completion:
        params: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": request.system,
            "messages": _to_wire(request.messages),
            "tools": [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in request.tools
            ],
            "cache_control": {"type": "ephemeral"},
        }
        if request.effort:
            params["output_config"] = {"effort": request.effort}
        try:
            if request.model in self.fallback_models:
                async with self.client.beta.messages.stream(
                    **params, betas=[FALLBACK_BETA], fallbacks="default"
                ) as stream:
                    message = await stream.get_final_message()
            else:
                async with self.client.messages.stream(**params) as stream:
                    message = await stream.get_final_message()
        except anthropic.RateLimitError as exc:
            hint = retry_after_from_headers(getattr(getattr(exc, "response", None), "headers", None))
            raise TransientLLMError(str(exc), retry_after=hint) from exc
        except (anthropic.APIConnectionError, anthropic.InternalServerError) as exc:
            raise TransientLLMError(str(exc)) from exc
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise ProviderExhaustedError(str(exc)) from exc
        except anthropic.NotFoundError as exc:
            raise ProviderExhaustedError(str(exc), scope=SCOPE_MODEL) from exc
        except anthropic.APIStatusError as exc:
            if is_retryable_status(exc.status_code, _ALSO_RETRYABLE):
                raise TransientLLMError(str(exc)) from exc
            if _NO_CREDIT_TEXT in str(exc).lower():
                raise ProviderExhaustedError(str(exc)) from exc
            raise

        if message.stop_reason == STOP_REFUSAL:
            category = getattr(getattr(message, "stop_details", None), "category", None)
            raise RefusalError(f"request declined (category={category})")

        blocks = _strip_fallback_prefix(list(message.content))
        text = "".join(b.text for b in blocks if _is(b, _TEXT))
        calls = [
            ToolCall(id=b.id, name=b.name, arguments=dict(b.input or {}))
            for b in blocks
            if _is(b, _TOOL_USE)
        ]
        return Completion(
            text=text,
            tool_calls=calls,
            stop_reason=str(message.stop_reason),
            usage=TokenUsage(
                message.usage.input_tokens, message.usage.output_tokens,
                getattr(message.usage, "cache_creation_input_tokens", 0) or 0,
                getattr(message.usage, "cache_read_input_tokens", 0) or 0,
            ),
            raw=[b for b in blocks if not _is(b, _FALLBACK)],
            model=message.model,
        )

    async def list_models(self) -> list[str]:
        return [m.id async for m in self.client.models.list()]

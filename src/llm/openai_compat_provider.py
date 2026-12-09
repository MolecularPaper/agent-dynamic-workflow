"""OpenAI Chat Completions compatible providers.

The same adapter serves OpenAI and every server exposing the OpenAI Chat
Completions protocol with function tools (DeepSeek, xAI, Mistral, Groq,
OpenRouter, Ollama, vLLM, ...) by changing ``base_url``.
"""

from __future__ import annotations

import json
from typing import Any

import openai

from src.llm.base import (
    EMPTY_TURN_TEXT,
    INVALID_JSON,
    SCOPE_MODEL,
    ChatMessage,
    Completion,
    CompletionRequest,
    LLMError,
    LLMProvider,
    ProviderExhaustedError,
    TokenUsage,
    ToolCall,
    TransientLLMError,
    retry_after_from_headers,
    retry_after_from_text,
)

# Error codes of a 429 that no retry can clear: the account has no credit (OpenAI ``insufficient_quota``).
_NO_CREDIT_CODES = frozenset({"insufficient_quota", "billing_hard_limit_reached", "billing_not_active"})
_NO_API_KEY = "not-needed"  # sent when no key is configured: the SDK requires one, a local server ignores it


def _error_code(exc: openai.APIStatusError) -> str:
    code = getattr(exc, "code", None)
    body = getattr(exc, "body", None)
    if not code and isinstance(body, dict):
        error = body.get("error")
        code = (error.get("code") or error.get("type")) if isinstance(error, dict) else body.get("code")
    return str(code or "")


def _to_wire(system: str, messages: list[ChatMessage]) -> list[dict[str, Any]]:
    wire: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for msg in messages:
        if msg.role == "tool":
            wire.append({"role": "tool", "tool_call_id": msg.tool_call_id, "content": msg.content})
        elif msg.role == "assistant":
            # content may only be null next to tool_calls; an empty turn (the executor nudges after it)
            # gets a placeholder, as in the Anthropic adapter
            item: dict[str, Any] = {"role": "assistant",
                                    "content": msg.content or (None if msg.tool_calls else EMPTY_TURN_TEXT)}
            if msg.tool_calls:
                item["tool_calls"] = [
                    {"id": c.id, "type": "function",
                     "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False)}}
                    for c in msg.tool_calls
                ]
            wire.append(item)
        else:
            wire.append({"role": "user", "content": msg.content})
    return wire


class OpenAICompatProvider(LLMProvider):
    def __init__(self, name: str, api_key: str | None, base_url: str | None = None,
                 max_tokens_param: str = "max_completion_tokens", client: openai.AsyncOpenAI | None = None):
        self.name = name
        self.client = client or openai.AsyncOpenAI(api_key=api_key or _NO_API_KEY, base_url=base_url)
        self.max_tokens_param = max_tokens_param

    async def complete(self, request: CompletionRequest) -> Completion:
        params: dict[str, Any] = {
            "model": request.model,
            "messages": _to_wire(request.system, request.messages),
            self.max_tokens_param: request.max_tokens,
        }
        if request.tools:
            params["tools"] = [
                {"type": "function",
                 "function": {"name": t.name, "description": t.description, "parameters": t.input_schema}}
                for t in request.tools
            ]
        # Classified by the SDK's exception classes, not by ``is_retryable_status``: an error no clause below
        # names (the statuses 408 and 409 among them) is raised as the SDK raised it.
        try:
            resp = await self.client.chat.completions.create(**params)
        except openai.RateLimitError as exc:
            if _error_code(exc) in _NO_CREDIT_CODES:  # a 429 that is not a rate limit: retrying cannot help
                raise ProviderExhaustedError(str(exc)) from exc
            hint = retry_after_from_headers(getattr(getattr(exc, "response", None), "headers", None))
            raise TransientLLMError(str(exc), retry_after=hint or retry_after_from_text(str(exc))) from exc
        except (openai.AuthenticationError, openai.PermissionDeniedError) as exc:
            raise ProviderExhaustedError(str(exc)) from exc  # bad key, no permission, no credit (xAI: 403)
        except openai.NotFoundError as exc:
            raise ProviderExhaustedError(str(exc), scope=SCOPE_MODEL) from exc  # the account has no such model
        except (openai.APIConnectionError, openai.InternalServerError) as exc:
            raise TransientLLMError(str(exc)) from exc
        if not resp.choices:
            raise LLMError("empty response")
        choice = resp.choices[0]
        calls: list[ToolCall] = []
        for tc in choice.message.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {INVALID_JSON: tc.function.arguments}
            if not isinstance(args, dict):  # valid JSON that is not an object: reported to the model as a tool error
                args = {INVALID_JSON: tc.function.arguments}
            calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=args))
        usage = resp.usage
        return Completion(
            text=choice.message.content or "",
            tool_calls=calls,
            stop_reason=str(choice.finish_reason),
            usage=TokenUsage(getattr(usage, "prompt_tokens", 0) or 0, getattr(usage, "completion_tokens", 0) or 0),
            model=resp.model,
        )

    async def list_models(self) -> list[str]:
        return [m.id async for m in self.client.models.list()]

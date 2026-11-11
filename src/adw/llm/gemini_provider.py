"""Google Gemini via the ``google-genai`` SDK (optional extra: ``pip install agent-dynamic-workflow[gemini]``).

Not exercised against the live API in this repository's test-suite.
"""

from __future__ import annotations

from typing import Any

import httpx

from adw.llm.base import (
    ChatMessage,
    Completion,
    CompletionRequest,
    LLMError,
    LLMProvider,
    ProviderExhaustedError,
    TokenUsage,
    ToolCall,
    TransientLLMError,
    retry_after_from_text,
)

RETRYABLE = frozenset({408, 409, 429})


def classify_api_error(code: int, text: str) -> Exception | None:
    """The ADW error for a Gemini ``APIError`` (None: not ours to classify, re-raise as it is).

    A 429 names how long to wait (``retryDelay``); a free-tier quota of ``limit: 0`` means the account may not
    use that model at all, which no wait clears. 401/403 and a rejected key are the provider's, 404 the model's."""
    lowered = text.lower()
    if code == 429:
        if "limit: 0" in lowered:
            return ProviderExhaustedError(text, scope="model")
        return TransientLLMError(text, retry_after=retry_after_from_text(text))
    if code in (401, 403) or "api key not valid" in lowered or "api_key_invalid" in lowered:
        return ProviderExhaustedError(text)
    if code == 404:
        return ProviderExhaustedError(text, scope="model")
    if code in RETRYABLE or code >= 500:
        return TransientLLMError(text)
    return None


class GeminiProvider(LLMProvider):
    def __init__(self, api_key: str | None):
        try:
            from google import genai
            from google.genai import errors, types
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise LLMError("google-genai is not installed; install the 'gemini' extra") from exc
        self.name = "gemini"
        self._types = types
        self._api_error = errors.APIError
        self.client = genai.Client(api_key=api_key)

    def _contents(self, messages: list[ChatMessage]) -> list[Any]:
        t = self._types
        contents: list[Any] = []
        for msg in messages:
            if msg.role == "user":
                contents.append(t.Content(role="user", parts=[t.Part(text=msg.content)]))
            elif msg.role == "assistant":
                if msg.raw is not None:
                    contents.append(msg.raw)
                else:
                    contents.append(t.Content(role="model", parts=[t.Part(text=msg.content or "")]))
            else:
                part = t.Part.from_function_response(name=msg.tool_name or "tool", response={"result": msg.content})
                contents.append(t.Content(role="user", parts=[part]))
        return contents

    async def complete(self, request: CompletionRequest) -> Completion:
        t = self._types
        config = t.GenerateContentConfig(
            system_instruction=request.system,
            max_output_tokens=request.max_tokens,
            tools=[
                t.Tool(function_declarations=[
                    t.FunctionDeclaration(name=s.name, description=s.description, parameters_json_schema=s.input_schema)
                    for s in request.tools
                ])
            ] if request.tools else None,
        )
        try:
            resp = await self.client.aio.models.generate_content(
                model=request.model, contents=self._contents(request.messages), config=config
            )
        except self._api_error as exc:
            classified = classify_api_error(getattr(exc, "code", 0) or 0, str(exc))
            if classified is not None:
                raise classified from exc
            raise
        except httpx.TransportError as exc:
            raise TransientLLMError(str(exc)) from exc
        calls = [
            ToolCall(id=fc.id or f"call_{i}", name=fc.name, arguments=dict(fc.args or {}))
            for i, fc in enumerate(resp.function_calls or [])
        ]
        meta = resp.usage_metadata
        raw = resp.candidates[0].content if resp.candidates else None
        return Completion(
            text=resp.text or "" if not calls else "",
            tool_calls=calls,
            stop_reason="tool_use" if calls else "end_turn",
            usage=TokenUsage(getattr(meta, "prompt_token_count", 0) or 0,
                             getattr(meta, "candidates_token_count", 0) or 0),
            raw=raw,
            model=request.model,
        )

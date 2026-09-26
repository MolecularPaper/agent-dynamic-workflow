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
    TokenUsage,
    ToolCall,
    TransientLLMError,
)

RETRYABLE = frozenset({408, 409, 429})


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
            code = getattr(exc, "code", 0) or 0
            if code in RETRYABLE or code >= 500:
                raise TransientLLMError(str(exc)) from exc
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

"""Rules that more than one place of the LLM layer applies: which API statuses a provider retries, the placeholder
of an empty assistant turn, and the score that bounds the models of a team."""

from __future__ import annotations

from types import SimpleNamespace

import anthropic
import httpx
import openai

from src.domain.org import OrgRegistry
from src.domain.seed import default_registry
from src.llm import anthropic_provider, openai_compat_provider
from src.llm.anthropic_provider import AnthropicProvider
from src.llm.base import (
    ChatMessage,
    CompletionRequest,
    LLMError,
    ProviderExhaustedError,
    TransientLLMError,
    UsageLimitError,
    is_retryable_status,
)
from src.llm.catalog import ModelCatalog, ModelInfo
from src.llm.claude_code_provider import ClaudeCodeProvider
from src.llm.gemini_provider import classify_api_error
from src.llm.openai_compat_provider import OpenAICompatProvider
from src.llm.router import ModelRouter
from tests.unit.test_claude_code_provider import fake_sdk, result

STATUSES = range(400, 600)
REQUEST = CompletionRequest(model="m", system="s", messages=[ChatMessage(role="user", content="p")], tools=[])

RETRIED = "retried"
PROVIDER_OUT = "provider taken out"
MODEL_OUT = "model taken out"
PAUSED = "paused until the plan limit resets"
FAILED = "failed"
UNCLASSIFIED = "left as the SDK raised it"


def outcome(error: BaseException | None) -> str:
    """What the runtime does with the error a provider raised for a failed call."""
    if isinstance(error, TransientLLMError):
        return RETRIED
    if isinstance(error, ProviderExhaustedError):
        return MODEL_OUT if error.scope == "model" else PROVIDER_OUT
    if isinstance(error, UsageLimitError):
        return PAUSED
    return FAILED if isinstance(error, LLMError) else UNCLASSIFIED


def expected(below_500: dict[int, str], otherwise: str) -> dict[int, str]:
    """Every provider retries a server error; below 500 it names the statuses it treats specially."""
    return {status: RETRIED if status >= 500 else below_500.get(status, otherwise) for status in STATUSES}


def response(status: int) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("POST", "https://api.invalid/v1"))


# ---------------------------------------------------------------------- retried statuses
def test_the_shared_rule_retries_timeouts_conflicts_and_server_errors():
    assert {s for s in STATUSES if is_retryable_status(s)} == {408, 409, *range(500, 600)}
    assert not is_retryable_status(429) and is_retryable_status(429, frozenset({429}))  # a provider's own addition


async def test_the_anthropic_adapter_decides_every_error_status_as_before():
    # the SDK's own mapping from a status to the exception class it raises
    sdk = anthropic.AsyncAnthropic(api_key="k")

    async def decide(status: int) -> str:
        def stream(**_):
            raise sdk._make_status_error("boom", body=None, response=response(status))

        provider = AnthropicProvider(client=SimpleNamespace(messages=SimpleNamespace(stream=stream)))
        try:
            await provider.complete(REQUEST)
        except Exception as exc:  # noqa: BLE001 - the class of the error is what is compared
            return outcome(exc)
        return "no error"

    assert {s: await decide(s) for s in STATUSES} == expected(
        {401: PROVIDER_OUT, 403: PROVIDER_OUT, 404: MODEL_OUT, 408: RETRIED, 409: RETRIED, 429: RETRIED}, UNCLASSIFIED)


async def test_the_openai_adapter_decides_every_error_status_as_before():
    sdk = openai.AsyncOpenAI(api_key="k")

    async def decide(status: int) -> str:
        async def create(**_):
            raise sdk._make_status_error("boom", body=None, response=response(status))

        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        try:
            await OpenAICompatProvider("openai", "k", client=client).complete(REQUEST)
        except Exception as exc:  # noqa: BLE001 - the class of the error is what is compared
            return outcome(exc)
        return "no error"

    # 408 and 409 are not retried here: the adapter classifies by the SDK's exception classes only
    assert {s: await decide(s) for s in STATUSES} == expected(
        {401: PROVIDER_OUT, 403: PROVIDER_OUT, 404: MODEL_OUT, 429: RETRIED}, UNCLASSIFIED)


def test_the_gemini_adapter_decides_every_error_status_as_before():
    assert {s: outcome(classify_api_error(s, "boom")) for s in STATUSES} == expected(
        {401: PROVIDER_OUT, 403: PROVIDER_OUT, 404: MODEL_OUT, 408: RETRIED, 409: RETRIED, 429: RETRIED}, UNCLASSIFIED)


async def test_the_claude_code_provider_decides_every_error_status_as_before():
    async def decide(status: int) -> str:
        async def failed_turn(rec, n):
            return [result(is_error=True, subtype="error_during_execution", api_error_status=status, result="boom")]

        sdk, _ = fake_sdk(failed_turn)
        try:
            await ClaudeCodeProvider(sdk=sdk).run_agent(model="m", system="s", prompt="p", handlers=[], effort=None,
                                                        max_turns=5, done=lambda: False)
        except Exception as exc:  # noqa: BLE001 - the class of the error is what is compared
            return outcome(exc)
        return "no error"

    # a rejected login (401/403) waits for the operator, and 429 is the plan limit: neither takes the provider out
    assert {s: await decide(s) for s in STATUSES} == expected(
        {401: RETRIED, 403: RETRIED, 408: RETRIED, 409: RETRIED, 429: PAUSED}, FAILED)


# ---------------------------------------------------------------------- wire formats
def test_an_empty_assistant_turn_gets_the_same_placeholder_from_both_adapters():
    empty = [ChatMessage(role="assistant", content="")]
    assert anthropic_provider._to_wire(empty) == [
        {"role": "assistant", "content": [{"type": "text", "text": "(no text)"}]}]
    assert openai_compat_provider._to_wire("s", empty)[1] == {"role": "assistant", "content": "(no text)"}


# ---------------------------------------------------------------------- team ceiling
def staffed_org() -> OrgRegistry:
    org = default_registry()
    org.add_team("develop", "core", "Core", "python")
    org.add_worker("develop", "core", "alice", "Alice", "dev")
    return org


def tiered_router() -> ModelRouter:
    catalog = ModelCatalog([
        ModelInfo(id="management", provider="anthropic", performance_score=90),
        ModelInfo(id="upper", provider="other", performance_score=70),
        ModelInfo(id="middle", provider="other", performance_score=50),
        ModelInfo(id="lower", provider="other", performance_score=40),
    ])
    return ModelRouter(catalog, {"anthropic", "other"}, "management", "quality_first")


def team_models(org: OrgRegistry) -> list[str | None]:
    team = org.department("develop").team("core")
    return [team.leader.model, *(w.model for w in team.workers)]


def test_a_team_stays_below_its_manager_when_assigned_and_when_moved_off_a_blocked_model():
    router, org = tiered_router(), staffed_org()
    router.assign(org)
    assert org.department("develop").manager.model == "upper"
    assert team_models(org) == ["middle", "middle"]
    router.block(model="middle")
    router.reassign_blocked(org)
    assert team_models(org) == ["lower", "lower"]  # not "upper": the Manager's score bounds the team both times


def test_a_team_under_a_manager_acting_as_division_stays_below_the_management_model_both_times():
    router, org = tiered_router(), staffed_org()
    org.add_division("platform", "Platform", "infra", ["develop"])
    router.assign(org)
    assert org.department("develop").manager.model == "management"
    assert team_models(org) == ["upper", "upper"]
    router.block(model="upper")
    router.reassign_blocked(org)
    assert team_models(org) == ["middle", "middle"]

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.agents.executor import AgentError, AgentExecutor, inline_refs
from src.agents.schemas import DeptPlan, ReviewDecision
from src.domain.envelope import Envelope, MsgType, StoredMessage, Verdict
from src.domain.work import RunView
from src.i18n import t
from src.llm import anthropic_provider, openai_compat_provider
from src.llm.base import ChatMessage, CompletionRequest, TransientLLMError
from src.llm.catalog import ModelCatalog, ModelInfo
from src.llm.fake_provider import FakeProvider

CAT = ModelCatalog([ModelInfo(id="m", provider="fake", performance_score=50, price_in=1, price_out=2)])


def test_an_executor_built_without_limits_uses_the_workflow_defaults():
    from src.config import WorkflowConfig

    ex, wf = AgentExecutor({}, CAT), WorkflowConfig()
    assert (ex.max_turns, ex._max_parallel) == (wf.max_agent_turns, wf.max_parallel_llm) == (40, 8)
    assert (ex.tool_repeat_limit, ex.tool_idle_limit) == (wf.tool_repeat_limit, wf.tool_idle_limit) == (3, 30)
    assert ex.retry_delays == (2, 4, 8, 16) and ex.max_retry_wait == 60.0


async def test_executor_retries_invalid_submission_and_reports_cost():
    def responder(req, step):
        if step == 0:
            return [("submit", {"verdict": "MAYBE", "comments": "x"})]
        assert "invalid submission" in req.messages[-1].content
        return [("submit", {"verdict": "APPROVE", "comments": "ok"})]

    ex = AgentExecutor({"fake": FakeProvider(responder)}, CAT)
    result, usage = await ex.run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert result.verdict == Verdict.APPROVE
    assert usage.input_tokens == 2000 and usage.usd == pytest.approx((2000 * 1 + 400 * 2) / 1e6)


async def test_the_cost_of_a_provider_called_with_an_api_key_is_billed_in_full():
    ex = AgentExecutor({"fake": FakeProvider(lambda req, step: [("submit", {"verdict": "APPROVE", "comments": ""})])}, CAT)
    _, usage = await ex.run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert usage.usd > 0 and usage.subscription_usd == 0 and usage.billed_usd == usage.usd


async def test_executor_nudges_text_only_answers_and_enforces_check():
    calls = []

    def responder(req, step):
        calls.append(step)
        if step == 0:
            return "I think it's fine"
        return [("submit", {"verdict": "FEEDBACK", "comments": "c"})]

    async def check(result):
        return None if len(calls) > 2 else "try again"

    ex = AgentExecutor({"fake": FakeProvider(responder)}, CAT)
    result, _ = await ex.run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision, check=check)
    assert result.verdict == Verdict.FEEDBACK and calls == [0, 1, 2]


async def test_executor_gives_up_after_max_turns_and_retries_transient_errors():
    ex = AgentExecutor({"fake": FakeProvider(lambda r, s: "no")}, CAT, max_turns=3)
    with pytest.raises(AgentError):
        await ex.run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision)

    attempts = []

    class Flaky(FakeProvider):
        async def complete(self, request):
            attempts.append(1)
            if len(attempts) < 3:
                raise TransientLLMError("overloaded")
            return await super().complete(request)

    ex = AgentExecutor({"fake": Flaky(lambda r, s: [("submit", {"verdict": "APPROVE", "comments": ""})])}, CAT,
                       retry_delays=(0, 0, 0))
    result, _ = await ex.run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert result.verdict == Verdict.APPROVE and len(attempts) == 3


def test_inline_refs_removes_defs():
    schema = inline_refs(DeptPlan.model_json_schema())
    assert "$defs" not in str(schema) and "$ref" not in str(schema)
    assert schema["properties"]["assignments"]["items"]["properties"]["team"]["type"] == "string"


def test_anthropic_wire_groups_tool_results():
    raw = [SimpleNamespace(type="tool_use", id="t1")]
    wire = anthropic_provider._to_wire([
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", raw=raw),
        ChatMessage(role="tool", tool_call_id="t1", content="r1"),
        ChatMessage(role="tool", tool_call_id="t2", content="r2", is_error=True),
    ])
    assert [m["role"] for m in wire] == ["user", "assistant", "user"]
    assert wire[1]["content"] is raw
    assert [b["tool_use_id"] for b in wire[2]["content"]] == ["t1", "t2"] and wire[2]["content"][1]["is_error"]


def test_anthropic_strips_blocks_before_fallback_boundary():
    blocks = [SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text="a"),
              SimpleNamespace(type="fallback"), SimpleNamespace(type="text", text="b")]
    kept = anthropic_provider._strip_fallback_prefix(blocks)
    assert [b.type for b in kept] == ["text", "text"]


def test_openai_wire_format():
    from src.llm.base import ToolCall

    wire = openai_compat_provider._to_wire("sys", [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", tool_calls=[ToolCall("c1", "read_file", {"path": "a"})]),
        ChatMessage(role="tool", tool_call_id="c1", content="data"),
    ])
    assert wire[0] == {"role": "system", "content": "sys"}
    assert wire[2]["tool_calls"][0]["function"]["arguments"] == '{"path": "a"}'
    assert wire[3] == {"role": "tool", "tool_call_id": "c1", "content": "data"}
    assert wire[2]["content"] is None  # null is valid next to tool_calls

    empty = openai_compat_provider._to_wire("sys", [ChatMessage(role="assistant", content="")])
    assert empty[1] == {"role": "assistant", "content": "(no text)"}  # neither text nor tool calls


def _msg(**kw) -> StoredMessage:
    base = {"run": "r", "sender": "a", "to": "b"}
    return StoredMessage(envelope=Envelope(**{**base, **kw}), message_id="1")


def test_runview_state_ignores_plan_and_proposal_reviews():
    view = RunView([
        _msg(type=MsgType.WORK_ORDER, work_item="W1/d"),
        _msg(type=MsgType.SUBMISSION, work_item="W1/d"),
        _msg(type=MsgType.REVIEW, work_item="W1/d", payload={"verdict": "APPROVE"}),
        _msg(type=MsgType.REVIEW, work_item="W1/d", payload={"verdict": "FEEDBACK", "scope": "plan"}),
    ])
    assert view.is_approved("W1/d")
    assert not view.open_for_submission("W1/d")
    assert view.review_rounds("W1/d", "a", scope="plan") == 1
    assert view.review_rounds("W1/d", "a") == 0


class _FakeStream:
    def __init__(self, message):
        self.message = message

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_final_message(self):
        return self.message


def _fake_anthropic(message, calls):
    """Fake client that rejects keyword arguments the real SDK methods would reject."""
    import inspect

    import anthropic

    real = anthropic.AsyncAnthropic(api_key="test")

    def make(real_method):
        signature = inspect.signature(real_method)

        def stream(**kwargs):
            signature.bind(**kwargs)  # raises TypeError on unknown/missing arguments
            calls.append(kwargs)
            return _FakeStream(message)

        return stream

    return SimpleNamespace(messages=SimpleNamespace(stream=make(real.messages.stream)),
                           beta=SimpleNamespace(messages=SimpleNamespace(stream=make(real.beta.messages.stream))))


async def test_anthropic_request_shape_and_refusal():
    from src.llm.anthropic_provider import FALLBACK_BETA, AnthropicProvider
    from src.llm.base import CompletionRequest, RefusalError, ToolSpec

    msg = SimpleNamespace(
        stop_reason="tool_use", model="claude-opus-5",
        content=[SimpleNamespace(type="text", text="ok"),
                 SimpleNamespace(type="tool_use", id="t1", name="submit", input={"a": 1})],
        usage=SimpleNamespace(input_tokens=10, output_tokens=5),
    )
    calls: list[dict] = []
    provider = AnthropicProvider(fallback_models=frozenset({"claude-opus-5"}), client=_fake_anthropic(msg, calls))
    req = CompletionRequest(model="claude-opus-5", system="s", messages=[ChatMessage(role="user", content="hi")],
                            tools=[ToolSpec("submit", "d", {"type": "object"})], effort="high")
    out = await provider.complete(req)
    assert out.tool_calls[0].arguments == {"a": 1} and out.text == "ok"
    sent = calls[0]
    assert sent["betas"] == [FALLBACK_BETA] and sent["fallbacks"] == "default"
    assert sent["cache_control"] == {"type": "ephemeral"}  # top-level automatic prompt caching
    plain = AnthropicProvider(client=_fake_anthropic(msg, calls))  # non-fallback model path
    await plain.complete(req)
    assert "betas" not in calls[-1] and calls[-1]["cache_control"] == {"type": "ephemeral"}
    assert sent["output_config"] == {"effort": "high"} and "tool_choice" not in sent and "thinking" not in sent

    refused = SimpleNamespace(stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"), content=[],
                              usage=SimpleNamespace(input_tokens=0, output_tokens=0), model="claude-opus-5")
    provider = AnthropicProvider(client=_fake_anthropic(refused, []))
    with pytest.raises(RefusalError):
        await provider.complete(req)


async def test_cached_input_tokens_are_counted_in_cost():
    from src.llm.anthropic_provider import AnthropicProvider
    from src.llm.base import CompletionRequest

    msg = SimpleNamespace(
        stop_reason="tool_use", model="m",
        content=[SimpleNamespace(type="tool_use", id="t1", name="submit",
                                 input={"verdict": "APPROVE", "comments": ""})],
        usage=SimpleNamespace(input_tokens=100, output_tokens=10, cache_creation_input_tokens=1000,
                              cache_read_input_tokens=5000),
    )
    provider = AnthropicProvider(client=_fake_anthropic(msg, []))
    out = await provider.complete(CompletionRequest(model="m", system="s", messages=[ChatMessage(role="user", content="x")],
                                                    tools=[]))
    assert out.usage.total_input == 6100
    cat = ModelCatalog([ModelInfo(id="m", provider="anthropic", performance_score=50, price_in=4, price_out=20)])
    ex = AgentExecutor({"anthropic": provider}, cat)
    _, usage = await ex.run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert usage.input_tokens == 6100
    expected = (100 * 4 + 10 * 20 + 1000 * 4 * 1.25 + 5000 * 4 * 0.1) / 1e6
    assert usage.usd == pytest.approx(expected)


async def test_agent_error_carries_spend_so_far():
    ex = AgentExecutor({"fake": FakeProvider(lambda r, s: "no")}, CAT, max_turns=3)
    with pytest.raises(AgentError) as info:
        await ex.run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert info.value.usage.input_tokens == 300 and info.value.usage.usd > 0

    class Broken(FakeProvider):
        async def complete(self, request):
            if request.messages[-1].role == "tool":
                raise RuntimeError("provider exploded")
            return await super().complete(request)

    ex = AgentExecutor({"fake": Broken(lambda r, s: [("submit", {"verdict": "MAYBE", "comments": ""})])}, CAT)
    with pytest.raises(AgentError) as info:
        await ex.run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert info.value.usage.input_tokens == 1000 and isinstance(info.value.__cause__, RuntimeError)


async def test_gemini_maps_retryable_errors_to_transient():
    from src.llm.gemini_provider import GeminiProvider

    class APIError(Exception):
        def __init__(self, code):
            super().__init__(f"{code} error")
            self.code = code

    class Types:
        GenerateContentConfig = staticmethod(lambda **kw: kw)

    def provider_raising(exc):
        async def generate_content(**kwargs):
            raise exc

        p = object.__new__(GeminiProvider)
        p._types, p._api_error = Types, APIError
        p.client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
        return p

    req = CompletionRequest(model="g", system="s", messages=[], tools=[])
    for code in (429, 503):
        with pytest.raises(TransientLLMError):
            await provider_raising(APIError(code)).complete(req)
    with pytest.raises(APIError):
        await provider_raising(APIError(400)).complete(req)


def test_resume_does_not_wait_on_runs_that_cannot_finish():
    from src.orchestration.context import resume_wait_reason

    directive = _msg(type=MsgType.DIRECTIVE)
    assert resume_wait_reason(RunView([directive]), dispatched=3) is None
    assert resume_wait_reason(RunView([directive]), dispatched=0) == t("commands.wait.nothing_pending")
    assert resume_wait_reason(RunView([directive, _msg(type=MsgType.FINAL_REPORT)]), 0) == t("commands.wait.finished")
    assert resume_wait_reason(RunView([directive, _msg(type=MsgType.CANCEL)]), 2) == t("commands.wait.cancelled")
    question = StoredMessage(envelope=Envelope(run="r", sender="director", to="user", type=MsgType.QUESTION,
                                               payload={"kind": "budget"}), message_id="q")
    assert "answer" in resume_wait_reason(RunView([directive, question]), 2)
    answered = _msg(type=MsgType.ANSWER, reply_to=question.envelope.id)
    assert resume_wait_reason(RunView([directive, question, answered]), 2) is None


async def test_openai_compat_request_shape_tool_parsing_and_transient_errors():
    import inspect

    import httpx
    import openai

    from src.llm.base import CompletionRequest, ToolSpec
    from src.llm.openai_compat_provider import OpenAICompatProvider

    real = openai.AsyncOpenAI(api_key="test")
    signature = inspect.signature(real.chat.completions.create)
    calls: list[dict] = []
    fn = SimpleNamespace
    response = fn(model="m", usage=fn(prompt_tokens=11, completion_tokens=3), choices=[fn(
        finish_reason="tool_calls",
        message=fn(content=None, tool_calls=[
            fn(id="c1", function=fn(name="submit", arguments='{"verdict": "APPROVE"}')),
            fn(id="c2", function=fn(name="read_file", arguments='{"path": ')),  # truncated JSON
        ]))])

    async def create(**kwargs):
        signature.bind(**kwargs)  # rejects arguments the real SDK method does not accept
        calls.append(kwargs)
        return response

    provider = OpenAICompatProvider("openai", "k", client=SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    req = CompletionRequest(model="m", system="s", messages=[ChatMessage(role="user", content="hi")],
                            tools=[ToolSpec("submit", "d", {"type": "object"})], max_tokens=123)
    out = await provider.complete(req)
    assert calls[0]["max_completion_tokens"] == 123 and calls[0]["tools"][0]["function"]["name"] == "submit"
    assert out.tool_calls[0].arguments == {"verdict": "APPROVE"}
    assert "__invalid_json__" in out.tool_calls[1].arguments
    assert (out.usage.input_tokens, out.usage.output_tokens) == (11, 3)

    async def timeout(**kwargs):
        raise openai.APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))

    provider.client.chat.completions.create = timeout
    with pytest.raises(TransientLLMError):
        await provider.complete(req)

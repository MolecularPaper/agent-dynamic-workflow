from __future__ import annotations

from types import SimpleNamespace

import pytest

from adw.agents.executor import AgentError, AgentExecutor, inline_refs
from adw.agents.schemas import DeptPlan, ReviewDecision
from adw.domain.envelope import Envelope, MsgType, StoredMessage, Verdict
from adw.domain.work import RunView
from adw.llm import anthropic_provider, openai_compat_provider
from adw.llm.base import ChatMessage, TransientLLMError
from adw.llm.catalog import ModelCatalog, ModelInfo
from adw.llm.fake_provider import FakeProvider

CAT = ModelCatalog([ModelInfo(id="m", provider="fake", performance_score=50, price_in=1, price_out=2)])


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
    from adw.llm.base import ToolCall

    wire = openai_compat_provider._to_wire("sys", [
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", tool_calls=[ToolCall("c1", "read_file", {"path": "a"})]),
        ChatMessage(role="tool", tool_call_id="c1", content="data"),
    ])
    assert wire[0] == {"role": "system", "content": "sys"}
    assert wire[2]["tool_calls"][0]["function"]["arguments"] == '{"path": "a"}'
    assert wire[3] == {"role": "tool", "tool_call_id": "c1", "content": "data"}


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

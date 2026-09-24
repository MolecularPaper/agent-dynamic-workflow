from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace

import pytest

from adw.agents.executor import AgentError, AgentExecutor, UsageLimitReached
from adw.agents.schemas import ReviewDecision
from adw.domain.envelope import MsgType, Verdict
from adw.domain.work import RunView
from adw.llm.base import AgentLoopOutcome, AgentLoopProvider, TokenUsage, TransientLLMError, UsageLimitError
from adw.llm.catalog import ModelCatalog, ModelInfo
from adw.llm.claude_code_provider import ClaudeCodeProvider
from adw.tools.base import Tool, ToolBox, schema
from tests.conftest import build_runtime
from tests.integration.scenario import Scenario

CAT = ModelCatalog([ModelInfo(id="m", provider="cc", performance_score=50, price_in=1, price_out=2)])


class ScriptedLoop(AgentLoopProvider):
    """Plays the model: calls the handed-over tools in order, like Claude Code would."""

    def __init__(self, calls, error=None, usd=0.01):
        self.name, self.calls, self.error, self.usd = "cc", calls, error, usd
        self.results: list[tuple[str, bool]] = []

    async def run_agent(self, *, model, system, prompt, handlers, effort, max_turns, done):
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        by_name = {h.spec.name: h for h in handlers}
        for name, args in self.calls:
            self.results.append(await by_name[name].call(args))
            if done():
                break
        return AgentLoopOutcome(usage=TokenUsage(100, 10, 0, 50), usd=self.usd)


async def test_loop_provider_runs_tools_validates_submit_and_accounts_spend():
    async def read(path: str) -> str:
        if path == "secret":
            raise PermissionError("denied")
        return f"content of {path}"

    box = ToolBox("wkr:x", [Tool("read_file", "read", schema({"path": {"type": "string"}}), read)])
    loop = ScriptedLoop([("read_file", {"path": "a.py"}), ("read_file", {"path": "secret"}),
                         ("submit", {"verdict": "MAYBE", "comments": ""}),
                         ("submit", {"verdict": "APPROVE", "comments": "ok"})])
    result, usage = await AgentExecutor({"cc": loop}, CAT).run(
        agent="a", model="m", system="s", prompt="p", output=ReviewDecision, toolbox=box)
    assert result.verdict == Verdict.APPROVE
    assert loop.results[0] == ("content of a.py", False)
    assert loop.results[1][1] is True and loop.results[2][1] is True  # tool error, invalid submission
    assert usage.input_tokens == 150 and usage.usd == pytest.approx(0.01)


async def test_loop_provider_failures_keep_the_spend():
    no_submit = ScriptedLoop([])
    with pytest.raises(AgentError) as info:
        await AgentExecutor({"cc": no_submit}, CAT).run(agent="a", model="m", system="s", prompt="p",
                                                        output=ReviewDecision)
    assert info.value.usage.usd == pytest.approx(0.01)

    limit = UsageLimitError("limit", resets_at=1234.0)
    limit.usage, limit.usd = TokenUsage(7, 1), 0.002
    with pytest.raises(UsageLimitReached) as info:
        await AgentExecutor({"cc": ScriptedLoop([], error=limit)}, CAT).run(
            agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert info.value.resets_at == 1234.0 and info.value.usage.usd == pytest.approx(0.002)

    flaky = ScriptedLoop([("submit", {"verdict": "APPROVE", "comments": ""})], error=TransientLLMError("529"))
    result, _ = await AgentExecutor({"cc": flaky}, CAT, retry_delays=(0,)).run(
        agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert result.verdict == Verdict.APPROVE


def fake_sdk(script):
    """Minimal stand-in for claude_agent_sdk: records options and lets ``script`` drive the tools."""
    rec = SimpleNamespace(options=None, prompts=[], tools={})

    class RateLimitEvent(SimpleNamespace):
        pass

    class ResultMessage(SimpleNamespace):
        pass

    def tool(name, description, input_schema):
        def wrap(fn):
            rec.tools[name] = fn
            return fn
        return wrap

    class Client:
        def __init__(self, options):
            rec.options = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def query(self, prompt):
            rec.prompts.append(prompt)

        async def receive_response(self):
            for item in await script(rec, len(rec.prompts), RateLimitEvent, ResultMessage):
                yield item

    sdk = SimpleNamespace(tool=tool, create_sdk_mcp_server=lambda name, tools: {"name": name},
                          ClaudeAgentOptions=lambda **kw: SimpleNamespace(**kw), ClaudeSDKClient=Client,
                          RateLimitEvent=RateLimitEvent, ResultMessage=ResultMessage)
    return sdk, rec


def result(ResultMessage, **kw):
    base = dict(usage={"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 5}, total_cost_usd=0.001,
                is_error=False, api_error_status=None, stop_reason="end_turn", subtype="success", errors=None,
                result="")
    return ResultMessage(**{**base, **kw})


async def test_claude_code_provider_options_nudge_and_usage():
    async def script(rec, n, RateLimitEvent, ResultMessage):
        if n == 2:  # answered in text first; submits after the nudge
            await rec.tools["submit"]({"verdict": "APPROVE", "comments": "ok"})
        # measured on claude-agent-sdk 0.2.159: usage is per query, total_cost_usd is cumulative
        return [result(ResultMessage, total_cost_usd=0.001 * n)]

    sdk, rec = fake_sdk(script)
    loop = ClaudeCodeProvider(sdk=sdk)
    out, usage = await AgentExecutor({"cc": loop}, CAT).run(agent="a", model="m", system="sys", prompt="do it",
                                                            output=ReviewDecision)
    assert out.verdict == Verdict.APPROVE
    o = rec.options
    assert o.tools == [] and o.allowed_tools == ["mcp__adw__submit"] and o.setting_sources == []
    assert o.permission_mode == "default" and o.system_prompt == "sys" and o.model == "m"
    assert rec.prompts[0] == "do it" and "submit" in rec.prompts[1]
    assert usage.input_tokens == 30 and usage.usd == pytest.approx(0.002)


async def test_a_rejected_rate_limit_event_on_a_successful_turn_is_not_a_failure():
    async def script(rec, n, RateLimitEvent, ResultMessage):  # observed live: window at 105%, turn still served
        await rec.tools["submit"]({"verdict": "APPROVE", "comments": ""})
        return [RateLimitEvent(rate_limit_info=SimpleNamespace(status="rejected", resets_at=1.0)),
                result(ResultMessage)]

    sdk, _ = fake_sdk(script)
    out, _ = await AgentExecutor({"cc": ClaudeCodeProvider(sdk=sdk)}, CAT).run(
        agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert out.verdict == Verdict.APPROVE


async def test_claude_code_provider_reports_the_usage_limit():
    async def script(rec, n, RateLimitEvent, ResultMessage):
        info = SimpleNamespace(status="rejected", resets_at=4242.0)
        return [RateLimitEvent(rate_limit_info=info), result(ResultMessage, is_error=True, api_error_status=429)]

    sdk, _ = fake_sdk(script)
    with pytest.raises(UsageLimitReached) as info:
        await AgentExecutor({"cc": ClaudeCodeProvider(sdk=sdk)}, CAT).run(
            agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert info.value.resets_at == 4242.0 and info.value.usage.input_tokens == 15


async def test_runtime_pauses_on_the_usage_limit_and_resumes_after_the_reset(repo):
    rt, messenger, provider, pr = build_runtime(repo, Scenario())
    rt.limit_resume_margin = 0.0
    calls = []

    class LimitedOnce:
        async def handle(self, env):
            calls.append(env.id)
            if len(calls) == 1:
                raise UsageLimitReached("limit", resets_at=time.time() + 0.2)

    rt.handlers["wkr"] = LimitedOnce()
    await rt.start()
    run = "r1"
    await rt.send(run, MsgType.TASK, "ldr:develop/core", "wkr:develop/core/alice", work_item="W1/x/K1")
    for _ in range(100):
        await asyncio.sleep(0.05)
        view = RunView(await messenger.history(run))
        if len(calls) == 2 and not view.unacked_actionable():
            break
    await rt.stop()
    view = RunView(await messenger.history(run))
    assert len(calls) == 2 and calls[0] == calls[1]  # the same message was handled again after the reset
    assert not view.unacked_actionable()
    assert any(e.payload.get("kind") == "usage_limit" for e in view.of_type(MsgType.STATUS))


@pytest.mark.skipif(not os.environ.get("ADW_LIVE_CLAUDE_CODE"), reason="set ADW_LIVE_CLAUDE_CODE=1 to call Claude Code")
async def test_live_claude_code_turn():
    live = ModelCatalog([ModelInfo(id="claude-haiku-4-5", provider="anthropic", performance_score=70,
                                   price_in=1, price_out=5)])
    out, usage = await AgentExecutor({"anthropic": ClaudeCodeProvider()}, live, max_turns=5).run(
        agent="a", model="claude-haiku-4-5", system="You review changes.",
        prompt="The change is trivially correct. Approve it with a one-word comment.", output=ReviewDecision)
    assert out.verdict == Verdict.APPROVE and usage.input_tokens > 0


async def test_cancel_is_not_held_back_by_a_usage_limit_pause(repo):
    rt, messenger, provider, pr = build_runtime(repo, Scenario())
    rt._limit_until = time.time() + 3600
    seen = []

    class Director:
        async def handle(self, env):
            seen.append(env.type)

    rt.handlers["director"] = Director()
    rt.handlers["wkr"] = Director()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    task = await rt.send("r1", MsgType.TASK, "ldr:d/t", "wkr:d/t/w", work_item="W1/d/t/K1")
    cancel = await rt.send("r1", MsgType.CANCEL, "user", "director")
    history = {m.envelope.id: m for m in await messenger.history("r1")}
    await rt._process(history[task.id])
    await rt._process(history[cancel.id])
    assert seen == [MsgType.CANCEL]  # the task waits for the reset, the cancel is handled now

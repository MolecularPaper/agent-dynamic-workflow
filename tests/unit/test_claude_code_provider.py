from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.agents.executor import AgentError, AgentExecutor, UsageLimitReached
from src.agents.schemas import ReviewDecision
from src.domain.envelope import MsgType, Verdict
from src.domain.work import RunView
from src.llm.base import AgentLoopOutcome, AgentLoopProvider, TokenUsage, TransientLLMError, UsageLimitError
from src.llm.catalog import ModelCatalog, ModelInfo
from src.llm.claude_code_provider import ClaudeCodeProvider, api_key_source, foreign_tools
from src.tools.base import Tool, ToolBox, schema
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


def sdk_types():
    """The optional claude-agent-sdk; only the tests that use it are skipped when it is missing."""
    return pytest.importorskip("claude_agent_sdk", reason="claude-agent-sdk (the claude-code extra) is not installed")


def fake_sdk(script):
    """The real claude_agent_sdk with only the client faked: options, tools and messages are the SDK's
    own types, so a renamed option or message field fails here instead of on the first live turn."""
    real = sdk_types()
    rec = SimpleNamespace(options=None, prompts=[], tools={})

    def tool(name, description, input_schema):
        def wrap(fn):
            rec.tools[name] = fn
            return real.tool(name, description, input_schema)(fn)
        return wrap

    class Client:
        def __init__(self, options):
            assert isinstance(options, real.ClaudeAgentOptions)
            rec.options = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def query(self, prompt):
            rec.prompts.append(prompt)

        async def receive_response(self):
            for item in await script(rec, len(rec.prompts)):
                yield item

    sdk = SimpleNamespace(tool=tool, create_sdk_mcp_server=real.create_sdk_mcp_server,
                          ClaudeAgentOptions=real.ClaudeAgentOptions, ClaudeSDKClient=Client,
                          RateLimitEvent=real.RateLimitEvent, ResultMessage=real.ResultMessage)
    return sdk, rec


def result(**kw):
    real = sdk_types()
    base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s",
                usage={"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 5}, total_cost_usd=0.001,
                stop_reason="end_turn", result="")
    return real.ResultMessage(**{**base, **kw})


def session_start(**fields):
    """The init message that opens a session, as the CLI sends it."""
    real = sdk_types()
    return real.SystemMessage(subtype="init", data={"type": "system", "subtype": "init", **fields})


def rejected(resets_at):
    real = sdk_types()
    return real.RateLimitEvent(rate_limit_info=real.RateLimitInfo(status="rejected", resets_at=resets_at),
                               uuid="u", session_id="s")


async def test_claude_code_provider_options_nudge_and_usage():
    async def script(rec, n):
        if n == 2:  # answered in text first; submits after the nudge
            await rec.tools["submit"]({"verdict": "APPROVE", "comments": "ok"})
        # measured on claude-agent-sdk 0.2.159: usage is per query, total_cost_usd is cumulative
        return [result(total_cost_usd=0.001 * n)]

    sdk, rec = fake_sdk(script)
    loop = ClaudeCodeProvider(sdk=sdk)
    out, usage = await AgentExecutor({"cc": loop}, CAT).run(agent="a", model="m", system="sys", prompt="do it",
                                                            output=ReviewDecision)
    assert out.verdict == Verdict.APPROVE
    o = rec.options
    assert o.tools == [] and o.allowed_tools == ["mcp__adw__submit"] and o.setting_sources == []
    assert o.permission_mode == "default" and o.system_prompt == "sys" and o.model == "m"
    # the MCP servers of the logged-in account stay out: only ADW's own server is loaded (see the next test)
    assert o.strict_mcp_config is True and o.env == {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
    assert list(o.mcp_servers) == ["adw"]
    assert rec.prompts[0] == "do it" and "submit" in rec.prompts[1]
    assert usage.input_tokens == 30 and usage.usd == pytest.approx(0.002)


async def test_a_session_is_started_from_the_configured_path_as_the_system_reads_it(tmp_path, monkeypatch):
    """The provider handed the SDK the configured path as the operator wrote it. ``~/.local/bin/claude`` then
    reached the system with its ``~``, and the SDK reported a machine without Claude Code ("Claude Code not
    found at"). Without a configured path the search stays with the SDK, which knows more places than PATH."""
    async def script(rec, n):
        await rec.tools["submit"]({"verdict": "APPROVE", "comments": ""})
        return [result()]

    async def started_from(cli_path: str | None) -> str | None:
        provider = ClaudeCodeProvider(cli_path=cli_path, sdk=sdk)
        await AgentExecutor({"cc": provider}, CAT).run(agent="a", model="m", system="s", prompt="p",
                                                       output=ReviewDecision)
        return rec.options.cli_path

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # what ``~`` stands for on Windows
    sdk, rec = fake_sdk(script)
    assert Path(await started_from(" ~/.local/bin/claude ") or "") == tmp_path / ".local/bin/claude"
    assert await started_from("/opt/claude/bin/claude") == "/opt/claude/bin/claude"
    for empty in (None, "", "  "):
        assert await started_from(empty) is None


def test_the_sdk_does_not_start_the_cli_a_second_time_only_to_read_its_version(monkeypatch):
    """Before every session the SDK ran `claude -v` with two seconds to answer. On the test host that start was
    mostly abandoned half way: 280 "exit status already read" warnings in three days, one more CLI start a turn."""
    sdk_types()
    monkeypatch.delenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", raising=False)
    sdk, _ = fake_sdk(None)
    ClaudeCodeProvider(sdk=sdk)
    assert os.environ["CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"] == "1"
    monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "")  # an operator who wants the check keeps it
    ClaudeCodeProvider(sdk=sdk)
    assert os.environ["CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"] == ""
    # the name is the one the SDK reads
    import claude_agent_sdk._internal.transport.subprocess_cli as transport
    assert "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK" in Path(transport.__file__).read_text(encoding="utf-8")


async def test_a_session_that_carries_tools_adw_did_not_give_it_is_reported(caplog):
    """On the third test run's host every agent session loaded the claude.ai connectors of the logged-in account:
    108 tools of Notion, Google Drive and others. The agents could not call them, but each model call carried
    111,000 input tokens of their definitions (900 without them); 717 million input tokens in 558 turns."""
    real = sdk_types()
    connectors = ["mcp__claude_ai_Notion__notion-search", "mcp__claude_ai_Google_Drive__search_files"]

    def init(tools):
        return real.SystemMessage(subtype="init", data={"type": "system", "subtype": "init", "tools": tools})

    assert foreign_tools(init(["mcp__adw__submit", *connectors])) == sorted(connectors)
    assert foreign_tools(init(["mcp__adw__submit", "mcp__adw__read_file"])) == []
    assert foreign_tools(real.SystemMessage(subtype="status", data={"tools": connectors})) == [] and foreign_tools(result()) == []

    async def script(rec, n):
        await rec.tools["submit"]({"verdict": "APPROVE", "comments": ""})
        return [init(["mcp__adw__submit", *connectors]), result()]

    sdk, _ = fake_sdk(script)
    provider = ClaudeCodeProvider(sdk=sdk)
    with caplog.at_level("WARNING", logger="src.llm.claude_code_provider"):
        for _ in range(2):  # the turn goes on; the warning is written once, not once per turn
            out, _ = await AgentExecutor({"cc": provider}, CAT).run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
            assert out.verdict == Verdict.APPROVE
    warnings = [r.getMessage() for r in caplog.records if "did not give it" in r.getMessage()]
    assert len(warnings) == 1 and "2 tool(s)" in warnings[0] and "mcp__claude_ai_Notion__notion-search" in warnings[0]


async def test_a_rejected_rate_limit_event_on_a_successful_turn_is_not_a_failure():
    async def script(rec, n):  # observed live: window at 105%, turn still served
        await rec.tools["submit"]({"verdict": "APPROVE", "comments": ""})
        return [rejected(1), result()]

    sdk, _ = fake_sdk(script)
    out, _ = await AgentExecutor({"cc": ClaudeCodeProvider(sdk=sdk)}, CAT).run(
        agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert out.verdict == Verdict.APPROVE


async def test_claude_code_provider_reports_the_usage_limit():
    async def script(rec, n):
        return [rejected(4242), result(is_error=True, api_error_status=429)]

    sdk, _ = fake_sdk(script)
    with pytest.raises(UsageLimitReached) as info:
        await AgentExecutor({"cc": ClaudeCodeProvider(sdk=sdk)}, CAT).run(
            agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert info.value.resets_at == 4242 and info.value.usage.input_tokens == 15


async def test_a_submission_accepted_before_the_usage_limit_is_kept():
    async def script(rec, n):  # submits, keeps talking and runs into the plan limit
        await rec.tools["submit"]({"verdict": "APPROVE", "comments": "ok"})
        return [rejected(9), result(is_error=True, api_error_status=429)]

    sdk, rec = fake_sdk(script)
    out, usage = await AgentExecutor({"cc": ClaudeCodeProvider(sdk=sdk)}, CAT).run(
        agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert out.verdict == Verdict.APPROVE and usage.input_tokens == 15 and len(rec.prompts) == 1


async def test_the_executor_keeps_a_result_accepted_before_the_usage_limit():
    class SubmitThenLimit(AgentLoopProvider):  # any loop provider: the executor keeps the result too
        name = "cc"

        async def run_agent(self, *, handlers, done, **_):
            await next(h for h in handlers if h.spec.name == "submit").call({"verdict": "APPROVE", "comments": ""})
            raise UsageLimitError("limit", resets_at=9.0)

    out, _ = await AgentExecutor({"cc": SubmitThenLimit()}, CAT).run(
        agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert out.verdict == Verdict.APPROVE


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


async def test_an_unreported_cost_is_priced_with_the_catalog():
    async def script(rec, n):
        if n == 1:
            await rec.tools["submit"]({"verdict": "APPROVE", "comments": ""})
        return [result(total_cost_usd=None)]

    sdk, _ = fake_sdk(script)
    _, usage = await AgentExecutor({"cc": ClaudeCodeProvider(sdk=sdk)}, CAT).run(
        agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert usage.usd == pytest.approx(CAT.get("m").cost(10, 2, 0, 5)) and usage.usd > 0

    async def limited(rec, n):
        return [rejected(9), result(is_error=True, api_error_status=429, total_cost_usd=None)]

    sdk, _ = fake_sdk(limited)
    with pytest.raises(UsageLimitReached) as info:
        await AgentExecutor({"cc": ClaudeCodeProvider(sdk=sdk)}, CAT).run(
            agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert info.value.usage.usd == pytest.approx(CAT.get("m").cost(10, 2, 0, 5))


# ---------------------------------------------------------------------------- who pays for a session
def test_only_an_init_message_that_names_an_api_key_says_the_session_is_billed():
    """``apiKeySource`` as the CLI bundled with claude-agent-sdk 0.2.159 (2.1.281) describes it: the three sources
    of an API key, and ``none`` for a session without one."""
    real = sdk_types()
    for source in ("ANTHROPIC_API_KEY", "apiKeyHelper", "/login managed key"):
        assert api_key_source(session_start(apiKeySource=source)) == source
    for login in ("none", "oauth", "", None):
        assert api_key_source(session_start(apiKeySource=login)) is None
    assert api_key_source(session_start(tools=[])) is None  # a CLI that names no source
    assert api_key_source(real.SystemMessage(subtype="status", data={"apiKeySource": "ANTHROPIC_API_KEY"})) is None
    assert api_key_source(result()) is None


async def test_the_cost_of_a_turn_on_the_login_is_kept_apart_from_what_an_api_key_is_billed(caplog):
    """Claude Code prices every turn at list price. On the login of a subscription nobody is billed that amount, so
    it is booked as the subscription part of the usage, which the run budget leaves out. A session that an API key
    pays for is billed, and is counted."""
    source = {"now": "none"}

    async def script(rec, n):
        await rec.tools["submit"]({"verdict": "APPROVE", "comments": ""})
        return [session_start(apiKeySource=source["now"]), result(total_cost_usd=0.004)]

    sdk, _ = fake_sdk(script)
    provider = ClaudeCodeProvider(sdk=sdk)
    executor = AgentExecutor({"cc": provider}, CAT)

    async def turn():
        _, usage = await executor.run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
        return usage

    usage = await turn()
    assert provider.subscription
    assert usage.usd == usage.subscription_usd == pytest.approx(0.004) and usage.billed_usd == 0

    source["now"] = "ANTHROPIC_API_KEY"
    with caplog.at_level("WARNING", logger="src.llm.claude_code_provider"):
        billed = [await turn() for _ in range(2)]
    assert not provider.subscription
    assert all(u.subscription_usd == 0 and u.billed_usd == u.usd == pytest.approx(0.004) for u in billed)
    warnings = [r.getMessage() for r in caplog.records if "paid with an API key" in r.getMessage()]
    assert len(warnings) == 1 and "ANTHROPIC_API_KEY" in warnings[0]  # once, not once per turn

    source["now"] = "none"  # the operator took the key away: the login pays again
    assert (await turn()).billed_usd == 0 and provider.subscription


async def test_catalog_priced_cost_and_the_cost_before_a_failure_are_subscription_spend_on_the_login():
    async def unreported(rec, n):
        await rec.tools["submit"]({"verdict": "APPROVE", "comments": ""})
        return [result(total_cost_usd=None)]

    sdk, _ = fake_sdk(unreported)
    _, usage = await AgentExecutor({"cc": ClaudeCodeProvider(sdk=sdk)}, CAT).run(
        agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert usage.subscription_usd == usage.usd > 0 and usage.billed_usd == 0

    async def limited(rec, n):
        return [rejected(9), result(is_error=True, api_error_status=429, total_cost_usd=0.003)]

    sdk, _ = fake_sdk(limited)
    with pytest.raises(UsageLimitReached) as info:
        await AgentExecutor({"cc": ClaudeCodeProvider(sdk=sdk)}, CAT).run(
            agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert info.value.usage.subscription_usd == info.value.usage.usd == pytest.approx(0.003)


async def test_a_loop_provider_that_names_no_subscription_is_billed():
    loop = ScriptedLoop([("submit", {"verdict": "APPROVE", "comments": ""})])
    _, usage = await AgentExecutor({"cc": loop}, CAT).run(agent="a", model="m", system="s", prompt="p",
                                                          output=ReviewDecision)
    assert not loop.subscription
    assert usage.subscription_usd == 0 and usage.billed_usd == usage.usd == pytest.approx(0.01)


@pytest.mark.skipif(not os.environ.get("ADW_LIVE_CLAUDE_CODE"), reason="set ADW_LIVE_CLAUDE_CODE=1 to call Claude Code")
async def test_live_claude_code_turn():
    live = ModelCatalog([ModelInfo(id="claude-haiku-4-5", provider="anthropic", performance_score=70,
                                   price_in=1, price_out=5)])
    out, usage = await AgentExecutor({"anthropic": ClaudeCodeProvider()}, live, max_turns=5).run(
        agent="a", model="claude-haiku-4-5", system="You review changes.",
        prompt="The change is trivially correct. Approve it with a one-word comment.", output=ReviewDecision)
    assert out.verdict == Verdict.APPROVE and usage.input_tokens > 0
    # a turn carries ADW's prompt and tools and nothing else (with the account's connectors it was over 200,000)
    assert usage.input_tokens < 20_000


async def test_cancel_is_not_held_back_by_a_usage_limit_pause(repo):
    from src.orchestration.pauses import ProviderPause

    rt, messenger, provider, pr = build_runtime(repo, Scenario())
    rt._pauses["fake"] = ProviderPause(provider="fake", kind="usage_limit", until=time.time() + 3600)
    seen = []

    class Director:
        async def handle(self, env):
            seen.append(env.type)

    rt.handlers["director"] = Director()
    rt.handlers["mgr"] = Director()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    order = await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    history = {m.envelope.id: m for m in await messenger.history("r1")}
    await rt._process(history[order.id])
    assert seen == [] and rt._pauses["fake"].runs == {"r1"}  # the manager (on the paused provider) waits
    assert rt.health()["paused_runs"] == ["r1"] and rt.health()["pauses"][0]["kind"] == "usage_limit"
    cancel = await rt.send("r1", MsgType.CANCEL, "user", "director")
    history = {m.envelope.id: m for m in await messenger.history("r1")}
    await rt._process(history[cancel.id])
    assert seen == [MsgType.CANCEL]  # the cancel is handled now, during the pause

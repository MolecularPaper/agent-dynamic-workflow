from __future__ import annotations

import asyncio
import logging
import os
import stat
import sys
import textwrap
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import pytest

from src.agents.executor import AgentExecutor
from src.agents.schemas import ReviewDecision
from src.domain.envelope import Verdict
from src.llm.antigravity_cli import CliFailure, ModelResponse, NotLoggedIn, PlanLimit, PromptEnd, ToolStep
from src.llm.antigravity_provider import AntigravityProvider
from src.llm.base import (
    SUBMIT_NUDGE,
    LLMError,
    ProviderExhaustedError,
    TokenUsage,
    ToolHandler,
    ToolSpec,
    TransientLLMError,
    TurnLimitError,
    UsageLimitError,
)
from src.llm.catalog import ModelCatalog, ModelInfo
from src.llm.cli_process import CliProcessClosed

MODEL = "gemini-helium-low"


@dataclass
class Call:
    """A tool call of the model: the session sends it to the tool server like the MCP client of the CLI."""

    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)


def response(input_tokens: int = 1000, output_tokens: int = 100, cached: int = 0) -> ModelResponse:
    return ModelResponse(TokenUsage(input_tokens, output_tokens, cache_read_tokens=cached))


def ended(error: str | None = None, usage: TokenUsage | None = None) -> PromptEnd:
    return PromptEnd(error, usage or TokenUsage())


def foreign(tool: str) -> ToolStep:
    return ToolStep(tool, own=False, finished=False)


class FakeSession:
    """Plays a session of the CLI: for each prompt, the events scripted for it."""

    def __init__(self, cli: FakeCli, started: dict[str, Any]):
        self._cli = cli
        self._started = started
        self._events: list[Any] = []

    async def started(self) -> str:
        return self._cli.agent

    async def prompt(self, text: str) -> None:
        self._cli.prompts.append(text)
        self._events = list(self._cli.turns.pop(0))
        if self._cli.connects and len(self._cli.prompts) == 1:
            await self._send("tools/list")

    async def read(self) -> Any:
        event = self._events.pop(0)
        if isinstance(event, Exception):
            raise event
        if isinstance(event, Call):
            answer = await self._send("tools/call", {"name": event.tool, "arguments": event.arguments})
            self._cli.answers.append(answer.get("result") or answer.get("error"))
            return ToolStep(f"mcp_adw_{event.tool}", own=True, finished=True)
        return event

    async def _send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        headers = {"Authorization": f"Bearer {self._started['token']}"}
        async with aiohttp.ClientSession() as http, http.post(self._started["url"], json=message,
                                                              headers=headers) as answer:
            return await answer.json()

    def failure(self) -> CliFailure | None:
        return self._cli.failure

    async def aclose(self) -> None:
        self._cli.closed += 1

    async def kill(self) -> None:
        self._cli.killed += 1


class FakeCli:
    """Plays the ``agy`` program: its login, its limits, its models and one scripted session per start."""

    def __init__(self, *turns: list[Any], login: bool | Exception = True, agent: str = "adw",
                 limits: list[PlanLimit] | Exception | None = None, failure: CliFailure | None = None,
                 models: list[str] | Exception | None = None, connects: bool = True):
        self.turns = list(turns)
        self.login, self.agent, self.limits, self.failure, self.models_listed = login, agent, limits, failure, models
        self.connects = connects
        self.path = ""
        self.logins = 0
        self.limit_reads = 0
        self.sessions: list[dict[str, Any]] = []
        self.prompts: list[str] = []
        self.answers: list[Any] = []
        self.closed = 0
        self.killed = 0

    def __call__(self, path: str) -> FakeCli:
        self.path = path
        return self

    async def account_login(self) -> bool:
        self.logins += 1
        if isinstance(self.login, Exception):
            raise self.login
        return self.login

    async def start_session(self, **started: Any) -> FakeSession:
        self.sessions.append(started)
        return FakeSession(self, started)

    async def plan_limits(self) -> list[PlanLimit]:
        self.limit_reads += 1
        if isinstance(self.limits, Exception):
            raise self.limits
        return list(self.limits or [PlanLimit(0.85, 1_800_000_000.0)])

    async def models(self) -> list[str]:
        if isinstance(self.models_listed, Exception):
            raise self.models_listed
        return list(self.models_listed or [])


class Tools:
    """ADW's side of a turn: a ``read_file`` tool and the ``submit`` that ends the turn."""

    def __init__(self):
        self.final: list[dict[str, Any]] = []
        self.read: list[dict[str, Any]] = []

    async def _read(self, args: dict[str, Any]) -> tuple[str, bool]:
        self.read.append(args)
        return f"content of {args.get('path')}", False

    async def _submit(self, args: dict[str, Any]) -> tuple[str, bool]:
        self.final[:] = [args]
        return "accepted; this turn is complete, stop now", False

    def handlers(self) -> list[ToolHandler]:
        schema = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
        return [ToolHandler(ToolSpec("read_file", "Read a file.", schema), self._read),
                ToolHandler(ToolSpec("submit", "Submit the result.", {"type": "object"}), self._submit)]

    def done(self) -> bool:
        return bool(self.final)


async def run(cli: FakeCli, tools: Tools | None = None, *, provider: AntigravityProvider | None = None,
              max_turns: int = 40):
    tools = tools or Tools()
    provider = provider or AntigravityProvider(cli=cli)
    return await provider.run_agent(model=MODEL, system="You are a Worker.", prompt="Do the task.",
                                    handlers=tools.handlers(), effort="high", max_turns=max_turns, done=tools.done)


def text_of(answer: dict[str, Any]) -> tuple[str, bool]:
    return answer["content"][0]["text"], answer["isError"]


async def test_the_session_has_adws_prompt_and_tools_and_ends_with_the_submission():
    tools = Tools()
    cli = FakeCli([response(1000, 100), Call("read_file", {"path": "a.py"}), response(1200, 50, cached=800),
                   Call("submit", {"verdict": "APPROVE"}), response(9999, 9999), ended()])

    outcome = await run(cli, tools, provider=AntigravityProvider(cli_path="/opt/agy", cli=cli))

    started = cli.sessions[0]
    assert cli.path == "/opt/agy"
    assert (started["model"], started["system"], started["tools"]) == (MODEL, "You are a Worker.", ["read_file", "submit"])
    assert started["url"].startswith("http://127.0.0.1:") and started["token"]
    assert "effort" not in started  # the effort is part of the model id
    assert cli.prompts == ["Do the task."]
    assert [text_of(a) for a in cli.answers] == [("content of a.py", False),
                                                 ("accepted; this turn is complete, stop now", False)]
    assert tools.final == [{"verdict": "APPROVE"}]
    # The response after the accepted result is not waited for.
    assert outcome.usage == TokenUsage(input_tokens=2200, output_tokens=150, cache_read_tokens=800)
    assert outcome.usd is None and cli.killed == 1


async def test_no_prompt_is_sent_to_a_cli_that_does_not_run_the_agent_of_adw():
    cli = FakeCli([ended()], agent="default")

    with pytest.raises(ProviderExhaustedError, match="runs the agent 'default'"):
        await run(cli)

    assert cli.prompts == [] and cli.killed == 1


async def test_a_cli_that_is_not_logged_in_is_out_of_the_routing_before_any_session():
    cli = FakeCli([ended()], login=NotLoggedIn())

    with pytest.raises(ProviderExhaustedError, match="agy login"):
        await run(cli)

    assert cli.sessions == []


async def test_only_the_login_of_an_account_is_a_subscription(caplog):
    account = FakeCli([Call("submit")], [Call("submit")])
    provider = AntigravityProvider(cli=account)
    assert provider.subscription is False  # nothing is known before the first session
    await run(account, provider=provider)
    await run(account, provider=provider)
    assert provider.subscription is True and account.logins == 1  # the login is read once

    other = FakeCli([Call("submit")], login=False)
    provider = AntigravityProvider(cli=other)
    with caplog.at_level(logging.WARNING):
        await run(other, provider=provider)
    assert provider.subscription is False
    assert "counts toward the run budget" in caplog.text


async def test_a_session_that_ends_without_a_submission_is_asked_to_finish():
    cli = FakeCli([response(), ended()], [response(), Call("submit", {"verdict": "APPROVE"})])

    outcome = await run(cli)

    assert cli.prompts == ["Do the task.", SUBMIT_NUDGE] and len(cli.sessions) == 1
    assert outcome.usage == TokenUsage(input_tokens=2000, output_tokens=200)


async def test_the_reminders_stop_after_two_and_the_spend_is_reported_without_a_result():
    tools = Tools()
    cli = FakeCli(*([response(), ended()] for _ in range(3)))

    outcome = await run(cli, tools)

    assert cli.prompts == ["Do the task.", SUBMIT_NUDGE, SUBMIT_NUDGE] and not tools.done()
    assert outcome.usage == TokenUsage(input_tokens=3000, output_tokens=300)


async def test_the_session_is_stopped_once_the_model_made_more_responses_than_its_steps():
    tools = Tools()
    cli = FakeCli([response(), Call("read_file", {"path": "a"}), response(), Call("read_file", {"path": "b"}),
                   response(), Call("read_file", {"path": "c"}), ended()])

    with pytest.raises(TurnLimitError, match="all 2 steps") as raised:
        await run(cli, tools, max_turns=2)

    assert tools.read == [{"path": "a"}, {"path": "b"}]  # the call of the third response is not waited for
    assert raised.value.usage == TokenUsage(input_tokens=3000, output_tokens=300) and cli.killed == 1


async def test_a_submission_in_the_last_step_is_accepted():
    tools = Tools()
    cli = FakeCli([response(), Call("read_file", {"path": "a"}), response(), Call("submit", {"verdict": "APPROVE"})])

    await run(cli, tools, max_turns=2)

    assert tools.done()


async def test_a_session_whose_model_runs_a_tool_that_is_not_adws_is_stopped():
    cli = FakeCli([response(), foreign("manage_task"), response(), ended()])

    with pytest.raises(LLMError, match="ran 'manage_task', a tool that is not ADW's") as raised:
        await run(cli)

    assert type(raised.value) is LLMError  # neither retried nor a reason to leave the routing
    assert raised.value.usage == TokenUsage(input_tokens=1000, output_tokens=100) and cli.killed == 1


@pytest.mark.parametrize(("failure", "error"), [
    (CliFailure("UNKNOWN", retryable=False), LLMError),
    (None, LLMError),
    (CliFailure("UNKNOWN", retryable=True), TransientLLMError),
    (CliFailure("UNAVAILABLE", retryable=False), TransientLLMError),
    (CliFailure("RESOURCE_EXHAUSTED", retryable=False), TransientLLMError),
    (CliFailure("UNAUTHENTICATED", retryable=False), ProviderExhaustedError),
    (CliFailure("PERMISSION_DENIED", retryable=False), ProviderExhaustedError),
])
async def test_a_failed_prompt_is_the_error_its_status_stands_for(failure, error):
    cli = FakeCli([response(), ended("the model API said no")], failure=failure)

    with pytest.raises(LLMError, match="the model API said no") as raised:
        await run(cli)

    assert type(raised.value) is error and raised.value.usage == TokenUsage(input_tokens=1000, output_tokens=100)
    assert cli.closed == 1 and cli.limit_reads == 1  # the CLI ended before its last words were read


async def test_a_rejected_login_is_read_again_before_the_next_session():
    cli = FakeCli([ended("no")], [Call("submit")], failure=CliFailure("UNAUTHENTICATED", retryable=False))
    provider = AntigravityProvider(cli=cli)

    with pytest.raises(ProviderExhaustedError):
        await run(cli, provider=provider)
    await run(cli, provider=provider)

    assert cli.logins == 2


async def test_a_used_up_plan_limit_is_a_usage_limit_with_the_time_it_is_full_again():
    limits = [PlanLimit(0.4, 1_900_000_000.0), PlanLimit(0.004, 1_800_000_000.0), PlanLimit(0.0, 1_850_000_000.0)]
    cli = FakeCli([response(), ended("quota exceeded")], limits=limits, failure=CliFailure("UNKNOWN", retryable=True))

    with pytest.raises(UsageLimitError, match="quota exceeded") as raised:
        await run(cli)

    assert raised.value.resets_at == 1_850_000_000.0  # the used up limit that is full again last
    assert raised.value.usage == TokenUsage(input_tokens=1000, output_tokens=100)


@pytest.mark.parametrize("limits", [CliProcessClosed("agy usage ended with code 1"), [PlanLimit(0.03, 1.0)], []])
async def test_a_failure_is_no_usage_limit_while_no_limit_is_read_as_used_up(limits):
    cli = FakeCli([ended("it failed")], limits=limits, failure=CliFailure("UNAVAILABLE", retryable=False))

    with pytest.raises(TransientLLMError):
        await run(cli)


async def test_a_used_up_limit_without_a_reset_time_names_none():
    cli = FakeCli([ended("quota exceeded")], limits=[PlanLimit(0.0, None)])

    with pytest.raises(UsageLimitError) as raised:
        await run(cli)

    assert raised.value.resets_at is None


async def test_a_result_accepted_before_the_prompt_failed_or_the_session_broke_is_kept():
    failed = FakeCli([response(), Call("submit", {"verdict": "APPROVE"}), ended("it failed")])
    broken = FakeCli([response(), Call("submit", {"verdict": "APPROVE"}), CliProcessClosed("agy stopped")])

    for cli in (failed, broken):
        tools = Tools()
        outcome = await run(cli, tools)
        assert tools.done() and outcome.usage == TokenUsage(input_tokens=1000, output_tokens=100)


async def test_a_session_that_breaks_outside_the_model_is_retried_with_its_spend():
    cli = FakeCli([response(), CliProcessClosed("agy stopped (it closed its output): killed")])

    with pytest.raises(TransientLLMError, match="session failed .CliProcessClosed.: agy stopped") as raised:
        await run(cli)

    assert raised.value.usage == TokenUsage(input_tokens=1000, output_tokens=100) and cli.killed == 1


async def test_a_cli_that_does_not_reach_the_tool_server_is_out_of_the_routing():
    cli = FakeCli([response(), ended()], [ended()], connects=False)

    with pytest.raises(ProviderExhaustedError, match="did not connect to the tool server") as raised:
        await run(cli)

    assert cli.prompts == ["Do the task."]  # it is not asked again
    assert raised.value.usage == TokenUsage(input_tokens=1000, output_tokens=100)


async def test_the_count_of_the_cli_replaces_a_lower_sum_of_the_responses():
    higher = FakeCli([response(1000, 100), ended(usage=TokenUsage(5000, 500))], [Call("submit")])
    lower = FakeCli([response(1000, 100), ended(usage=TokenUsage(10, 1))], [Call("submit")])

    assert (await run(higher)).usage == TokenUsage(5000, 500)
    assert (await run(lower)).usage == TokenUsage(1000, 100)


async def test_the_models_of_the_cli_are_listed():
    cli = FakeCli(models=["gemini-helium-high", "gemini-helium-low"])
    assert await AntigravityProvider(cli=cli).list_models() == ["gemini-helium-high", "gemini-helium-low"]
    assert cli.sessions == []  # listing starts no session

    broken = FakeCli(models=CliProcessClosed("agy models could not be started (agy)"))
    with pytest.raises(LLMError, match="could not list its models"):
        await AntigravityProvider(cli=broken).list_models()


async def test_the_executor_prices_an_antigravity_turn_with_the_catalog_and_books_an_account_login_apart():
    catalog = ModelCatalog([ModelInfo(id=MODEL, provider="antigravity", performance_score=90, price_in=2,
                                      price_out=10, price_cache_read=0.2)])

    async def spent(login: bool):
        cli = FakeCli([response(600_000, 100_000, cached=400_000), Call("submit", {"verdict": "MAYBE", "comments": ""}),
                       Call("submit", {"verdict": "APPROVE", "comments": "ok"})], login=login)
        result, used = await AgentExecutor({"antigravity": AntigravityProvider(cli=cli)}, catalog).run(
            agent="a", model=MODEL, system="s", prompt="p", output=ReviewDecision)
        assert result.verdict == Verdict.APPROVE and cli.answers[0]["isError"] is True  # an invalid submission
        return used

    on_plan = await spent(login=True)
    cost = 0.6 * 2 + 0.4 * 0.2 + 0.1 * 10  # uncached input, cached input, output (USD per million tokens)
    assert on_plan.usd == pytest.approx(cost) and on_plan.subscription_usd == pytest.approx(cost)
    with_key = await spent(login=False)
    assert with_key.usd == pytest.approx(cost) and with_key.subscription_usd == 0.0  # billed: it counts


# A stand-in for the ``agy`` program that works like it: it reads the files of its workspace, calls the tools of
# the MCP server and reports its steps. The closing response of the model never comes.
PROGRAM = textwrap.dedent("""\
    #!{python}
    import json, sys, time, urllib.request
    from pathlib import Path

    args = sys.argv[1:]
    if args == ["login", "--status"]:
        print("Signed in as someone@example.test (Google OAuth).")
        sys.exit(0)
    server = json.loads(Path(".agents", "mcp_config.json").read_text())["mcpServers"]["adw"]
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))

    def rpc(method, params=None):
        message = {{"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {{}}}}
        headers = {{**server["headers"], "Content-Type": "application/json"}}
        request = urllib.request.Request(server["serverUrl"], json.dumps(message).encode(), headers)
        return json.loads(direct.open(request).read())["result"]

    def emit(name, body):
        print(json.dumps({{"event": name, name: body}}), flush=True)

    usage = {{"input_tokens": 100, "output_tokens": 10, "thinking_tokens": 4, "cache_read_tokens": 0}}
    emit("init", {{"agent": args[args.index("--agent") + 1]}})
    for line in sys.stdin:
        assert sorted(tool["name"] for tool in rpc("tools/list")["tools"]) == sorted(server["tools"])
        for tool, arguments in (("read_file", {{"path": "notes.txt"}}), ("submit", {{"verdict": "APPROVE"}})):
            emit("step_update", {{"state": "DONE", "step_type": "agent_response", "usage": usage}})
            emit("step_update", {{"state": "ACTIVE", "step_type": "tool", "tool_name": "mcp_adw_" + tool}})
            rpc("tools/call", {{"name": tool, "arguments": arguments}})
            emit("step_update", {{"state": "DONE", "step_type": "tool", "tool_name": "mcp_adw_" + tool}})
        time.sleep(60)
""")


@pytest.mark.skipif(os.name == "nt", reason="the stand-in for the CLI is a script with a shebang line")
async def test_a_turn_through_a_program_that_works_like_the_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    program = tmp_path / "agy"
    program.write_text(PROGRAM.format(python=sys.executable))
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    tools = Tools()
    provider = AntigravityProvider(cli_path=str(program))

    outcome = await asyncio.wait_for(provider.run_agent(
        model=MODEL, system="You are a Worker.", prompt="Do the task.", handlers=tools.handlers(), effort=None,
        max_turns=10, done=tools.done), 30)

    assert tools.read == [{"path": "notes.txt"}] and tools.final == [{"verdict": "APPROVE"}]
    assert outcome.usage == TokenUsage(input_tokens=200, output_tokens=20) and provider.subscription is True
    assert list((tmp_path / "home" / "antigravity").iterdir()) == []  # the directory of the session is removed


@pytest.mark.skipif(not os.environ.get("ADW_LIVE_ANTIGRAVITY"),
                    reason="set ADW_LIVE_ANTIGRAVITY=<model id> to call the Antigravity CLI")
async def test_live_antigravity_turn():
    """One real turn through the logged-in ``agy`` program of this machine (it uses the plan's allowance)."""
    tools = Tools()
    outcome = await AntigravityProvider().run_agent(
        model=os.environ["ADW_LIVE_ANTIGRAVITY"], system="You are a careful assistant that works only through tools.",
        prompt="Read the file notes.txt with read_file, then call submit.", handlers=tools.handlers(), effort=None,
        max_turns=10, done=tools.done)
    assert tools.read and tools.done() and outcome.usage.output_tokens > 0

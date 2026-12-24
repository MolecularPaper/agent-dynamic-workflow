from __future__ import annotations

import base64
import logging
import os
from collections import deque
from typing import Any

import pytest

from src.agents.executor import AgentExecutor
from src.agents.schemas import ReviewDecision
from src.domain.envelope import Verdict
from src.llm.base import (
    INVALID_JSON,
    SCOPE_MODEL,
    LLMError,
    Picture,
    ProviderExhaustedError,
    RefusalError,
    TokenUsage,
    ToolHandler,
    ToolOutput,
    ToolSpec,
    TransientLLMError,
    TurnLimitError,
    UsageLimitError,
)
from src.llm.catalog import ModelCatalog, ModelInfo
from src.llm.cli_process import CliProcessClosed
from src.llm.codex_app_server import AppServerError, ServerMessage
from src.llm.codex_provider import CodexProvider

CHATGPT = {"account": {"type": "chatgpt", "email": None, "planType": "plus"}, "requiresOpenaiAuth": True}
API_KEY = {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True}
ISOLATED = {"thread": {"id": "th-1"}, "isolatedDynamicTools": True}
NUDGE = "Finish this turn by calling the `submit` tool with the required fields."


def call(request_id: int, tool: str, arguments: Any) -> ServerMessage:
    return ServerMessage("item/tool/call", {"threadId": "th-1", "turnId": "turn-1", "callId": f"c{request_id}",
                                            "tool": tool, "arguments": arguments}, request_id)


def usage(input_tokens: int, cached: int, output: int) -> ServerMessage:
    """The usage notification that follows every model response: the totals of the thread so far."""
    total = {"inputTokens": input_tokens, "cachedInputTokens": cached, "cacheWriteInputTokens": 0,
             "outputTokens": output, "reasoningOutputTokens": 0, "totalTokens": input_tokens + output}
    return ServerMessage("thread/tokenUsage/updated", {"threadId": "th-1", "tokenUsage": {"total": total}})


def ended(status: str = "completed", info: Any = None, message: str = "it failed") -> ServerMessage:
    error = None if status != "failed" else {"message": message, "codexErrorInfo": info}
    return ServerMessage("turn/completed", {"threadId": "th-1", "turn": {"id": "turn-1", "status": status,
                                                                         "error": error}})


class FakeServer:
    """Plays ``codex app-server`` behind the connection: answers the requests of the handshake and hands out, for
    each ``turn/start``, the messages scripted for that turn."""

    def __init__(self, *turns: list[ServerMessage], account: dict[str, Any] = CHATGPT,
                 started: dict[str, Any] | Exception = ISOLATED, limits: dict[str, Any] | Exception | None = None,
                 models: list[dict[str, Any]] | Exception | None = None):
        self.turns = list(turns)
        self.account, self.started, self.limits = account, started, limits
        self.models = models if isinstance(models, Exception) else list(models or [])
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.notified: list[str] = []
        self.answers: dict[int | str, dict[str, Any]] = {}  # what the client answered to each server request
        self.refused: list[tuple[int | str, str]] = []
        self.clis: list[str] = []
        self.closed = 0
        self._arriving: deque[ServerMessage] = deque()

    async def connect(self, cli: str) -> FakeServer:
        self.clis.append(cli)
        return self

    def sent(self, method: str) -> list[dict[str, Any]]:
        return [params for name, params in self.requests if name == method]

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.requests.append((method, params or {}))
        if method == "account/read":
            return self.account
        if method == "thread/start":
            return self._answer(self.started)
        if method == "turn/start":
            self._arriving.extend(self.turns.pop(0))
            return {"turn": {"id": "turn-1", "status": "inProgress"}}
        if method == "turn/interrupt":
            self._arriving.append(ended("interrupted"))
            return {}
        if method == "account/rateLimits/read":
            return self._answer(self.limits if self.limits is not None else AppServerError(method, "no account"))
        if method == "model/list":
            return self._answer(self.models if isinstance(self.models, Exception) else self.models.pop(0))
        return {}

    @staticmethod
    def _answer(value: dict[str, Any] | Exception) -> dict[str, Any]:
        if isinstance(value, Exception):
            raise value
        return value

    async def notify(self, method: str) -> None:
        self.notified.append(method)

    async def respond(self, request_id: int | str, result: dict[str, Any]) -> None:
        self.answers[request_id] = result

    async def refuse(self, request_id: int | str, method: str) -> None:
        self.refused.append((request_id, method))

    async def receive(self) -> ServerMessage:
        if not self._arriving:
            raise CliProcessClosed("codex app-server stopped (it closed its output)")
        return self._arriving.popleft()

    async def aclose(self) -> None:
        self.closed += 1


class Tools:
    """ADW's side of a turn: a ``read_file`` tool and the ``submit`` that ends the turn."""

    def __init__(self):
        self.final: list[dict[str, Any]] = []
        self.read: list[dict[str, Any]] = []

    async def _read(self, args: dict[str, Any]) -> tuple[str, bool]:
        self.read.append(args)
        if args.get("path") == "secret":
            return "error: denied", True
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


async def run(server: FakeServer, tools: Tools | None = None, *, provider: CodexProvider | None = None,
              effort: str | None = "high", max_turns: int = 40):
    tools = tools or Tools()
    provider = provider or CodexProvider(connect=server.connect)
    return await provider.run_agent(model="gpt-6.3-astra", system="You are a Worker.", prompt="Do the task.",
                                    handlers=tools.handlers(), effort=effort, max_turns=max_turns, done=tools.done)


async def test_the_thread_has_adws_prompts_and_tools_only_and_the_turn_runs_to_the_submission():
    server = FakeServer([call(0, "read_file", {"path": "a.py"}), call(1, "read_file", {"path": "secret"}),
                         usage(120, 20, 30), call(2, "submit", {"summary": "ok"}), usage(260, 60, 70), ended()])
    tools = Tools()
    outcome = await run(server, tools, provider=CodexProvider(cli_path="/opt/codex", connect=server.connect))

    assert server.clis == ["/opt/codex"]
    assert server.requests[0][0] == "initialize" and server.notified == ["initialized"]
    assert server.requests[0][1]["capabilities"] == {"experimentalApi": True}  # dynamic tools are experimental
    assert server.requests[0][1]["clientInfo"]["name"] == "adw"
    [thread] = server.sent("thread/start")
    assert thread["baseInstructions"] == "You are a Worker." and thread["developerInstructions"]
    # nothing of Codex's own reaches the model: no built-in tool, no MCP server, no AGENTS.md
    assert thread["isolatedDynamicTools"] is True and thread["environments"] == [] and thread["ephemeral"] is True
    assert thread["sandbox"] == "read-only" and thread["approvalPolicy"] == "never"
    assert thread["config"] == {"features": {"unbounded_connection_retries": False}}
    assert [t["name"] for t in thread["dynamicTools"]] == ["read_file", "submit"]
    assert thread["dynamicTools"][0] == {
        "type": "function", "name": "read_file", "description": "Read a file.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}
    assert server.sent("turn/start") == [{"threadId": "th-1", "input": [{"type": "text", "text": "Do the task."}],
                                          "model": "gpt-6.3-astra", "effort": "high"}]

    assert tools.read == [{"path": "a.py"}, {"path": "secret"}] and tools.final == [{"summary": "ok"}]
    assert server.answers[0] == {"contentItems": [{"type": "inputText", "text": "content of a.py"}], "success": True}
    assert server.answers[1] == {"contentItems": [{"type": "inputText", "text": "error: denied"}], "success": False}
    assert server.answers[2]["success"] is True
    # the totals of the thread, the cached input taken out of the input; Codex reports no cost
    assert outcome.usage == TokenUsage(200, 70, 0, 60) and outcome.usd is None
    assert server.closed == 1


async def test_a_model_without_effort_setting_is_sent_none():
    server = FakeServer([call(0, "submit", {}), ended()])
    await run(server, effort=None)
    assert "effort" not in server.sent("turn/start")[0]


async def test_no_turn_is_started_on_a_cli_that_does_not_confirm_the_isolation():
    # a server that does not know the parameter ignores it: its built-in tools would be the model's
    server = FakeServer([call(0, "submit", {}), ended()], started={"thread": {"id": "th-1"}})
    with pytest.raises(ProviderExhaustedError, match="update the Codex CLI"):
        await run(server)
    assert server.sent("turn/start") == [] and server.closed == 1


async def test_a_cli_that_is_not_logged_in_is_out_of_the_routing_before_any_thread():
    server = FakeServer(account={"account": None, "requiresOpenaiAuth": True})
    with pytest.raises(ProviderExhaustedError, match="codex login"):
        await run(server)
    assert server.sent("thread/start") == [] and server.closed == 1


async def test_only_the_login_of_a_chatgpt_plan_is_a_subscription(caplog):
    server = FakeServer([call(0, "submit", {}), ended()])
    plan = CodexProvider(connect=server.connect)
    assert plan.subscription is False  # nothing is known before the first session
    await run(server, provider=plan)
    assert plan.subscription is True

    billed = FakeServer([call(0, "submit", {}), ended()], [call(0, "submit", {}), ended()], account=API_KEY)
    keyed = CodexProvider(connect=billed.connect)
    with caplog.at_level(logging.WARNING, logger="src.llm.codex_provider"):
        await run(billed, provider=keyed)
        await run(billed, provider=keyed)
    assert keyed.subscription is False
    assert [r.getMessage() for r in caplog.records].count(
        "the Codex session is not paid with the login of a ChatGPT plan (account type: apiKey): "
        "its cost counts toward the run budget") == 1  # said once, not for every turn

    local = FakeServer([call(0, "submit", {}), ended()], account={"account": None, "requiresOpenaiAuth": False})
    own_model = CodexProvider(connect=local.connect)
    await run(local, provider=own_model)  # a model provider of the operator's Codex settings that needs no login
    assert own_model.subscription is False


async def test_a_turn_that_ends_without_a_submission_is_asked_to_finish_in_the_same_thread():
    server = FakeServer([usage(100, 0, 10), ended()], [call(0, "submit", {"summary": "late"}), usage(220, 0, 30), ended()])
    tools = Tools()
    outcome = await run(server, tools)
    assert [t["input"][0]["text"] for t in server.sent("turn/start")] == ["Do the task.", NUDGE]
    assert len(server.sent("thread/start")) == 1 and tools.final == [{"summary": "late"}]
    assert outcome.usage == TokenUsage(220, 30, 0, 0)


async def test_the_reminders_stop_after_two_and_the_spend_is_reported_without_a_result():
    server = FakeServer([usage(100, 0, 10), ended()], [usage(200, 0, 20), ended()], [usage(300, 0, 30), ended()])
    tools = Tools()
    outcome = await run(server, tools)
    assert len(server.sent("turn/start")) == 3 and not tools.done()
    assert outcome.usage == TokenUsage(300, 30, 0, 0)  # the executor reports the missing submission


async def test_the_turn_is_interrupted_once_the_model_has_used_its_steps():
    # two model responses are allowed; the calls of the third are refused and the turn is ended
    server = FakeServer([call(0, "read_file", {"path": "a"}), call(1, "read_file", {"path": "b"}), usage(100, 0, 10),
                         call(2, "read_file", {"path": "c"}), usage(200, 0, 20),
                         call(3, "read_file", {"path": "d"}), call(4, "submit", {})])
    tools = Tools()
    with pytest.raises(TurnLimitError, match="all 2 steps") as info:
        await run(server, tools, max_turns=2)
    assert tools.read == [{"path": "a"}, {"path": "b"}, {"path": "c"}] and not tools.done()
    assert server.answers[3]["success"] is False and server.answers[4]["success"] is False
    assert server.sent("turn/interrupt") == [{"threadId": "th-1", "turnId": "turn-1"}]  # asked once
    assert info.value.usage == TokenUsage(200, 20, 0, 0)


async def test_without_usage_notifications_the_tool_calls_are_the_steps():
    server = FakeServer([call(0, "read_file", {"path": "a"}), call(1, "read_file", {"path": "b"}),
                         call(2, "read_file", {"path": "c"})])
    tools = Tools()
    with pytest.raises(TurnLimitError):
        await run(server, tools, max_turns=2)
    assert tools.read == [{"path": "a"}, {"path": "b"}]


async def test_a_submission_in_the_last_step_is_accepted():
    server = FakeServer([call(0, "read_file", {"path": "a"}), usage(100, 0, 10), call(1, "submit", {"summary": "ok"}),
                         usage(200, 0, 20), ended()])
    tools = Tools()
    await run(server, tools, max_turns=2)
    assert tools.final == [{"summary": "ok"}] and server.sent("turn/interrupt") == []


@pytest.mark.parametrize(("info", "error", "scope"), [
    ("rateLimitExceeded", TransientLLMError, None),
    ("serverOverloaded", TransientLLMError, None),
    ("internalServerError", TransientLLMError, None),
    ({"responseTooManyFailedAttempts": {"httpStatusCode": 429}}, TransientLLMError, None),
    ({"responseStreamDisconnected": {"httpStatusCode": 503}}, TransientLLMError, None),
    ({"httpConnectionFailed": {"httpStatusCode": None}}, TransientLLMError, None),  # the network is down
    ("unauthorized", ProviderExhaustedError, "provider"),
    ({"httpConnectionFailed": {"httpStatusCode": 401}}, ProviderExhaustedError, "provider"),
    ({"httpConnectionFailed": {"httpStatusCode": 403}}, ProviderExhaustedError, "provider"),
    ("apiKeySpendLimitExceeded", ProviderExhaustedError, "provider"),
    ("organizationSpendLimitExceeded", ProviderExhaustedError, "provider"),
    ("modelNotFound", ProviderExhaustedError, SCOPE_MODEL),
    ({"httpConnectionFailed": {"httpStatusCode": 404}}, ProviderExhaustedError, SCOPE_MODEL),
    ("cyberPolicy", RefusalError, None),
    ("contextWindowExceeded", LLMError, None),
    ("other", LLMError, None),
    ({"httpConnectionFailed": {"httpStatusCode": 400}}, LLMError, None),
    (None, LLMError, None),
])
async def test_a_failed_turn_is_the_error_its_cause_stands_for(info, error, scope):
    server = FakeServer([usage(90, 0, 5), ended("failed", info, "the cause in words")])
    with pytest.raises(LLMError, match="the cause in words") as raised:
        await run(server)
    assert type(raised.value) is error
    assert getattr(raised.value, "scope", None) == scope
    assert raised.value.usage == TokenUsage(90, 5, 0, 0)  # what was spent before the failure
    assert server.closed == 1


async def test_the_plan_limit_is_a_usage_limit_with_the_reset_of_the_exhausted_window():
    limits = {"rateLimits": {"primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1798070000},
                             "secondary": {"usedPercent": 41, "windowDurationMins": 10080, "resetsAt": 1798500000}}}
    server = FakeServer([ended("failed", "usageLimitExceeded", "You've hit your usage limit.")], limits=limits)
    with pytest.raises(UsageLimitError, match="hit your usage limit") as raised:
        await run(server)
    assert raised.value.resets_at == 1798070000.0  # the weekly window is not the one that ran out

    both = {"rateLimits": {"primary": {"usedPercent": 100, "resetsAt": 1798070000},
                           "secondary": {"usedPercent": 100, "resetsAt": 1798500000}}}
    server = FakeServer([ended("failed", "usageLimitExceeded")], limits=both)
    with pytest.raises(UsageLimitError) as raised:
        await run(server)
    assert raised.value.resets_at == 1798500000.0  # the limit lasts until the later reset


@pytest.mark.parametrize("limits", [None, CliProcessClosed("gone"), {"rateLimits": {"primary": None}},
                                    {"rateLimits": {"primary": {"usedPercent": 30, "resetsAt": 1798070000}}}])
async def test_a_plan_limit_whose_reset_cannot_be_read_names_no_time(limits):
    server = FakeServer([ended("failed", "usageLimitExceeded")], limits=limits)
    with pytest.raises(UsageLimitError) as raised:
        await run(server)
    assert raised.value.resets_at is None  # the runtime then tries again after its own wait


async def test_a_result_accepted_before_the_turn_failed_or_the_session_broke_is_kept():
    server = FakeServer([call(0, "submit", {"summary": "ok"}), usage(50, 0, 5), ended("failed", "usageLimitExceeded")])
    assert (await run(server)).usage == TokenUsage(50, 5, 0, 0)

    server = FakeServer([call(0, "submit", {"summary": "ok"}), usage(50, 0, 5)])  # the process ends mid-turn
    assert (await run(server)).usage == TokenUsage(50, 5, 0, 0)
    assert server.closed == 1


async def test_a_session_that_breaks_outside_the_model_is_retried_with_its_spend():
    server = FakeServer([call(0, "read_file", {"path": "a"}), usage(50, 0, 5)])
    with pytest.raises(TransientLLMError, match="codex session failed .CliProcessClosed.") as raised:
        await run(server)
    assert raised.value.usage == TokenUsage(50, 5, 0, 0) and server.closed == 1


async def test_a_request_the_server_refuses_is_not_retried():
    server = FakeServer(started=AppServerError("thread/start", {"message": "unknown model provider"}))
    with pytest.raises(LLMError, match="codex refused a request .thread/start: unknown model provider.") as raised:
        await run(server)
    assert type(raised.value) is LLMError and server.closed == 1


async def test_every_request_of_the_server_but_a_tool_call_is_declined(caplog):
    command = ServerMessage("item/commandExecution/requestApproval", {"command": "rm -rf ."}, 7)
    patch = ServerMessage("item/fileChange/requestApproval", {}, 8)
    question = ServerMessage("item/tool/requestUserInput", {}, 9)
    server = FakeServer([command, patch, question, call(10, "submit", {}), ended()])
    with caplog.at_level(logging.WARNING, logger="src.llm.codex_provider"):
        await run(server)
    assert server.answers[7] == {"decision": "decline"} and server.answers[8] == {"decision": "decline"}
    assert server.refused == [(9, "item/tool/requestUserInput")]
    assert sum("declined" in r.getMessage() for r in caplog.records) == 3


async def test_an_unknown_tool_and_arguments_that_are_no_object_are_errors_the_model_can_correct():
    seen: list[dict[str, Any]] = []

    async def submit(args: dict[str, Any]) -> tuple[str, bool]:
        seen.append(args)
        return ("error: invalid submission", True) if INVALID_JSON in args else ("accepted", False)

    server = FakeServer([call(0, "shell", {"command": ["ls"]}), call(1, "submit", "{not json"), call(2, "submit", {}),
                         ended()])
    provider = CodexProvider(connect=server.connect)
    await provider.run_agent(model="m", system="s", prompt="p", effort=None, max_turns=40,
                             handlers=[ToolHandler(ToolSpec("submit", "Submit.", {"type": "object"}), submit)],
                             done=lambda: {} in seen)
    assert server.answers[0] == {"contentItems": [{"type": "inputText", "text": "error: unknown tool 'shell'"}],
                                 "success": False}
    assert seen == [{INVALID_JSON: "{not json"}, {}] and server.answers[1]["success"] is False


async def test_the_pictures_of_a_tool_result_are_passed_on_as_data_urls():
    async def look(args: dict[str, Any]) -> tuple[str, bool]:
        return ToolOutput("a screenshot", [Picture("image/png", b"\x89PNG")]), False

    server = FakeServer([call(0, "look", {}), ended()], [ended()], [ended()])
    provider = CodexProvider(connect=server.connect)
    await provider.run_agent(model="m", system="s", prompt="p", effort=None, max_turns=40, done=lambda: False,
                             handlers=[ToolHandler(ToolSpec("look", "Look.", {"type": "object"}), look)])
    encoded = base64.b64encode(b"\x89PNG").decode("ascii")
    assert server.answers[0]["contentItems"] == [{"type": "inputText", "text": "a screenshot"},
                                                 {"type": "inputImage", "imageUrl": f"data:image/png;base64,{encoded}"}]


async def test_the_models_of_the_cli_are_listed_page_by_page():
    server = FakeServer(models=[{"data": [{"id": "gpt-6.3-astra"}, {"id": "gpt-6-luna"}], "nextCursor": "next"},
                                {"data": [{"id": "gpt-5.5"}], "nextCursor": None}])
    assert await CodexProvider(connect=server.connect).list_models() == ["gpt-6.3-astra", "gpt-6-luna", "gpt-5.5"]
    assert server.sent("model/list") == [{}, {"cursor": "next"}] and server.closed == 1
    assert server.sent("thread/start") == []  # listing starts no thread

    broken = FakeServer(models=CliProcessClosed("codex app-server could not be started (codex)"))
    with pytest.raises(LLMError, match="could not list its models"):
        await CodexProvider(connect=broken.connect).list_models()


async def test_the_executor_prices_a_codex_turn_with_the_catalog_and_books_a_plan_login_apart():
    catalog = ModelCatalog([ModelInfo(id="gpt-6.3-astra", provider="codex", performance_score=90, price_in=2,
                                      price_out=10, price_cache_read=0.2)])

    async def spent(account: dict[str, Any]):
        server = FakeServer([call(0, "submit", {"verdict": "MAYBE", "comments": ""}),
                             call(1, "submit", {"verdict": "APPROVE", "comments": "ok"}),
                             usage(1_000_000, 400_000, 100_000), ended()], account=account)
        result, used = await AgentExecutor({"codex": CodexProvider(connect=server.connect)}, catalog).run(
            agent="a", model="gpt-6.3-astra", system="s", prompt="p", output=ReviewDecision)
        assert result.verdict == Verdict.APPROVE and server.answers[0]["success"] is False  # an invalid submission
        return used

    on_plan = await spent(CHATGPT)
    cost = 0.6 * 2 + 0.4 * 0.2 + 0.1 * 10  # uncached input, cached input, output (USD per million tokens)
    assert on_plan.usd == pytest.approx(cost) and on_plan.subscription_usd == pytest.approx(cost)
    with_key = await spent(API_KEY)
    assert with_key.usd == pytest.approx(cost) and with_key.subscription_usd == 0.0  # billed: it counts


@pytest.mark.skipif(not os.environ.get("ADW_LIVE_CODEX"), reason="set ADW_LIVE_CODEX=<model id> to call the Codex CLI")
async def test_live_codex_turn():
    """One real turn through the logged-in ``codex`` program of this machine (it uses the plan's allowance)."""
    tools = Tools()
    outcome = await CodexProvider().run_agent(
        model=os.environ["ADW_LIVE_CODEX"], system="You are a careful assistant that works only through tools.",
        prompt="Read the file notes.txt with read_file, then call submit.", handlers=tools.handlers(), effort=None,
        max_turns=10, done=tools.done)
    assert tools.read and tools.done() and outcome.usage.output_tokens > 0

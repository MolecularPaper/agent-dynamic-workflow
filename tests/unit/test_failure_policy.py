"""What happens to a message whose handler failed, and to a provider or model that cannot serve.

The second test run lost five messages to this path (a 403, the turn limit, a killed CLI, a start-up timeout):
the failure was reported and the message acked, so the sender waited for an answer that could not come and the
run stopped with nothing pending. A failed message now stays pending and is retried, moved to another model,
handed on as partial work, or kept as a visible dead letter.
"""

from __future__ import annotations

import asyncio
import copy
import math
import time
from types import SimpleNamespace

import httpx
import openai
import pytest

import src.orchestration.runtime as runtime_module
from src.agents.executor import (
    AgentError,
    AgentExecutor,
    ProviderExhausted,
    ProviderUnavailable,
    ToolLoopGuard,
    TurnLimitReached,
)
from src.agents.schemas import ReviewDecision
from src.config import AdwConfig, ProviderConfig
from src.domain.envelope import MsgType, Usage
from src.domain.org import REGISTRY_PATH
from src.domain.work import RunView
from src.i18n import t
from src.llm.base import (
    AgentLoopOutcome,
    AgentLoopProvider,
    ChatMessage,
    CompletionRequest,
    LLMError,
    ProviderExhaustedError,
    TokenUsage,
    TransientLLMError,
    TurnLimitError,
)
from src.llm.catalog import ModelCatalog, ModelInfo
from src.llm.claude_code_provider import ClaudeCodeProvider
from src.llm.fake_provider import FakeProvider
from src.llm.gemini_provider import classify_api_error
from src.llm.openai_compat_provider import OpenAICompatProvider
from src.orchestration.context import BudgetPaused
from src.problems import CLAUDE_CODE_LOGIN, CLAUDE_CODE_OUTDATED, PROVIDER_REJECTED
from src.tools.base import ToolBox
from src.tools.fs import fs_tools
from tests.conftest import build_runtime
from tests.unit.test_claude_code_provider import fake_sdk, result


class Failing:
    """A handler that raises what it is given, call by call (None or nothing left: it succeeds)."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0
        self.notes: list[str | None] = []

    async def handle(self, env):
        self.calls += 1
        self.notes.append(runtime_module._RETRY_NOTE.get())
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome


class Stub:
    async def handle(self, env):
        return None


async def until(condition, timeout: float = 30.0):
    """Wait until ``condition()`` (plain or async) is true and return its value. A fixed sleep turned a slow
    machine into a failed test (the 1 GB test host of the third run)."""
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("the awaited condition did not become true")
        await asyncio.sleep(0.01)


def catalog() -> ModelCatalog:
    """Management and Managers on ``fake``; the best Team model on ``gpt``, a weaker one on ``fake``."""
    return ModelCatalog([
        ModelInfo(id="claude-opus-5-5", provider="fake", performance_score=95, price_in=5, price_out=25,
                  supports_effort=True, context=1_000_000, domains=["general"]),
        ModelInfo(id="dept-model", provider="fake", performance_score=85, price_in=8, price_out=40,
                  context=200_000, domains=["general"]),
        ModelInfo(id="team-model", provider="gpt", performance_score=70, price_in=1, price_out=5,
                  context=200_000, domains=["general"]),
        ModelInfo(id="backup-model", provider="fake", performance_score=65, price_in=4, price_out=20,
                  context=200_000, domains=["general"]),
    ])


async def staffed(repo, **kw):
    """A run ``r1`` whose develop department has the team ``core`` with the worker ``alice`` (on ``gpt``)."""
    rt, messenger, provider, pr = build_runtime(
        repo, lambda *_: None, extra_providers={"gpt": FakeProvider(lambda *_: None, "gpt")}, catalog=catalog(), **kw)
    rt.handlers["director"] = Stub()
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    ctx = await rt.context("r1")

    def staff(org):
        org.add_team("develop", "core", "Core", "python")
        org.add_worker("develop", "core", "alice", "Alice", "careful")

    await rt.apply_org(ctx, staff, "staffed")
    assert rt.spec_for(ctx, "wkr:develop/core/alice").model == "team-model"
    return rt, messenger, ctx


async def view_of(messenger, run: str = "r1") -> RunView:
    return RunView(await messenger.history(run))


# ---------------------------------------------------------------------------- bounded retries and dead letters
async def test_a_failed_handler_is_retried_and_then_kept_as_a_dead_letter(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    director = rt.handlers["director"] = Failing(RuntimeError("boom 1"), RuntimeError("boom 2"), RuntimeError("boom 3"))
    await rt.start()
    directive = await rt.send("r1", MsgType.DIRECTIVE, "user", "director",
                              payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    view = await view_of(messenger)
    errors = view.of_type(MsgType.ERROR)
    assert director.calls == 3 and [e.payload["attempt"] for e in errors] == [1, 2, 3]
    assert [e.payload["retryable"] for e in errors] == [True, True, False] and errors[-1].payload["dead_letter"]
    assert all(e.reply_to == directive.id and e.payload["kind"] == "handler" for e in errors)
    # a failure no rule names keeps the error as it was raised
    assert errors[0].summary.startswith("director failed while handling DIRECTIVE: boom 1")
    assert all("diagnosis" not in e.payload for e in errors) and view.failures()[directive.id]["diagnosis"] is None
    # the message was never acked: it is pending as a dead letter, and no resume picks it up on its own
    assert [m.envelope.id for m in view.dead_letters()] == [directive.id] and view.pending() == []
    assert await rt.resume_pending("r1") == 0
    await rt.idle()
    assert director.calls == 3
    # the turns of a retried message are told what happened before
    assert director.notes[0] is None and "attempt 2" in director.notes[1] and "boom 1" in director.notes[1]
    assert "attempt 3" in director.notes[2] and "boom 2" in director.notes[2]
    # the operator redelivers it: a new set of attempts, and this time it works
    assert await rt.redeliver("r1") == 1
    await rt.idle()
    view = await view_of(messenger)
    assert director.calls == 4 and director.notes[3] is None
    assert view.dead_letters() == [] and view.unacked_actionable() == [] and view.failures() == {}
    assert await rt.redeliver_command("r1") == t("commands.no_undeliverable", run="r1")
    await rt.stop()


async def test_a_handler_that_succeeds_on_its_second_attempt_loses_nothing(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    director = rt.handlers["director"] = Failing(TurnLimitReached("director did not submit within 10 turns"))
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    view = await view_of(messenger)
    assert director.calls == 2 and len(view.of_type(MsgType.ERROR)) == 1
    assert view.unacked_actionable() == [] and view.dead_letters() == []
    await rt.stop()


async def test_an_explicit_resume_redelivers_the_dead_letters(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    rt.cfg.workflow.max_handler_attempts = 1
    director = rt.handlers["director"] = Failing(RuntimeError("boom"))
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    assert director.calls == 1 and len((await view_of(messenger)).dead_letters()) == 1
    await rt.resume("r1")  # /adw resume: the operator asked for a retry now
    await rt.idle()
    assert director.calls == 2 and (await view_of(messenger)).unacked_actionable() == []
    await rt.stop()


async def test_a_worker_out_of_turns_on_every_attempt_hands_its_partial_work_to_the_leader(repo):
    rt, messenger, ctx = await staffed(repo)
    rt.cfg.workflow.max_handler_attempts = 2
    leader = rt.handlers["ldr"] = Failing()
    worker = rt.handlers["wkr"]
    limit = TurnLimitReached("wkr:develop/core/alice did not submit a valid result within 10 turns")

    async def out_of_turns(env):
        tree = await rt.git.ensure_worktree(env.branch)
        (tree / "half.py").write_text("x = 1\n")  # what the turn got done before it ran out
        raise limit

    worker.execute = out_of_turns
    branch = "adw/r1/develop.w1/core/alice.k1"
    await rt.git.create_branch(branch, ctx.work_branch)
    task = await rt.send("r1", MsgType.TASK, "ldr:develop/core", "wkr:develop/core/alice",
                         work_item="W1/develop/core/K1", branch=branch,
                         payload={"instructions": "write half.py and more", "kind": "work"})
    await rt.idle()
    view = await view_of(messenger)
    submission = view.last(MsgType.SUBMISSION, work_item="W1/develop/core/K1")
    assert submission is not None and submission.to == "ldr:develop/core" and submission.reply_to == task.id
    assert submission.payload["outcome"] == "incomplete" and submission.summary.startswith("INCOMPLETE")
    assert "half.py" in await rt.git.out("show", "--stat", "--format=", submission.payload["commit"])
    errors = [e for e in view.of_type(MsgType.ERROR) if e.reply_to == task.id]
    assert [e.payload.get("partial", False) for e in errors] == [False, True] and view.dead_letters() == []
    assert leader.calls == 1 and view.unacked_actionable() == []  # the Leader reviews it; nothing waits for good
    await rt.stop()


async def test_a_worker_that_delivers_nothing_acceptable_does_not_stop_the_run(repo):
    """Out of turns is one way not to deliver; a submission refused every time is another. In both the Leader
    gets what there is, inside the paths of the task: the run does not wait for an operator on one task."""
    rt, messenger, ctx = await staffed(repo)
    rt.cfg.workflow.max_handler_attempts, rt.cfg.workflow.ownership = 2, "enforce"
    leader = rt.handlers["ldr"] = Failing()
    worker = rt.handlers["wkr"]
    me = "wkr:develop/core/alice"

    async def never_accepted(env):
        tree = await rt.git.ensure_worktree(env.branch)
        (tree / "docs" / "qa").mkdir(parents=True, exist_ok=True)
        (tree / "docs" / "qa" / "REPORT.md").write_text("# report\n")  # the deliverable, inside the paths
        (tree / "-").write_text("# 1 CXX-DetectStdlib.h\n")  # left by a build command
        (tree / "README.md").write_text("# changed by the worker\n")  # a tracked file of somebody else
        (tree / "notes.txt").write_text("mine\n")
        rt.audit.record(me, "write_file", "notes.txt")  # a new file the Worker wrote outside its paths
        raise AgentError(f"{me} did not submit a valid result")

    worker.execute = never_accepted
    branch = "adw/r1/develop.w1/core/alice.k1"
    await rt.git.create_branch(branch, ctx.work_branch)
    task = await rt.send("r1", MsgType.TASK, "ldr:develop/core", me, work_item="W1/develop/core/K1", branch=branch,
                         payload={"instructions": "write the report", "kind": "work", "paths": ["docs/qa/REPORT.md"]})
    await rt.idle()
    view = await view_of(messenger)
    submission = view.last(MsgType.SUBMISSION, work_item="W1/develop/core/K1")
    assert submission is not None and submission.to == "ldr:develop/core" and submission.payload["outcome"] == "incomplete"
    assert "did not submit a valid result" in submission.payload["notes"]
    assert "undid changes outside the paths of the task: ['README.md', 'notes.txt']" in submission.payload["notes"]
    assert submission.payload["byproducts_removed"] == ["-"]
    assert (await rt.git.out("show", "--name-only", "--format=", submission.payload["commit"])).split() == ["docs/qa/REPORT.md"]
    assert (await rt.git.out("show", f"{branch}:README.md")) == "# demo"  # the other file is as it was
    errors = [e for e in view.of_type(MsgType.ERROR) if e.reply_to == task.id]
    assert [e.payload.get("partial", False) for e in errors] == [False, True] and view.dead_letters() == []
    assert leader.calls == 1 and view.unacked_actionable() == []
    await rt.stop()


async def test_unfinished_work_keeps_a_change_inside_a_path_the_reviewer_added_to_the_task(repo):
    """The paths that bind unfinished work are those that bind a submission: a path a reviewer added with its
    FEEDBACK is the Worker's to change, so what the Worker did there is committed and not undone."""
    rt, messenger, ctx = await staffed(repo)
    rt.cfg.workflow.max_handler_attempts, rt.cfg.workflow.ownership = 2, "enforce"
    rt.handlers["ldr"] = Failing()
    worker = rt.handlers["wkr"]
    me, leader, item = "wkr:develop/core/alice", "ldr:develop/core", "W1/develop/core/K1"

    async def first_round(env):
        return None  # the round before the review is not what is looked at here

    async def never_accepted(env):
        tree = await rt.git.ensure_worktree(env.branch)
        (tree / "docs" / "qa").mkdir(parents=True, exist_ok=True)
        (tree / "docs" / "qa" / "REPORT.md").write_text("# report\n")  # inside the paths of the task
        (tree / "notes.txt").write_text("as the review asked\n")  # inside the path the review added
        rt.audit.record(me, "write_file", "notes.txt")
        (tree / "README.md").write_text("# changed by the worker\n")  # outside both
        raise AgentError(f"{me} did not submit a valid result")

    worker.execute = first_round
    branch = "adw/r1/develop.w1/core/alice.k1"
    await rt.git.create_branch(branch, ctx.work_branch)
    await rt.send("r1", MsgType.TASK, leader, me, work_item=item, branch=branch,
                  payload={"instructions": "write the report", "kind": "work", "paths": ["docs/qa/REPORT.md"]})
    await rt.idle()
    worker.execute = never_accepted
    review = await rt.send("r1", MsgType.REVIEW, leader, me, work_item=item, branch=branch,
                           payload={"verdict": "FEEDBACK", "comments": "record the result in notes.txt as well",
                                    "add_paths": ["notes.txt"]})
    await rt.idle()
    view = await view_of(messenger)
    submission = view.last(MsgType.SUBMISSION, work_item=item)
    assert submission is not None and submission.reply_to == review.id and submission.payload["outcome"] == "incomplete"
    assert (await rt.git.out("show", "--name-only", "--format=", submission.payload["commit"])).split() == \
        ["docs/qa/REPORT.md", "notes.txt"]
    assert "undid changes outside the paths of the task: ['README.md']" in submission.payload["notes"]
    assert (await rt.git.out("show", f"{branch}:README.md")) == "# demo"
    await rt.stop()


# ---------------------------------------------------------------------------- providers that cannot serve
async def test_an_exhausted_provider_is_taken_out_and_its_agents_move_to_another_model(repo):
    rt, messenger, ctx = await staffed(repo)
    worker = rt.handlers["wkr"] = Failing(
        ProviderExhausted("wkr: Error code: 403 - no credits", "gpt", "team-model", "provider"))
    task = await rt.send("r1", MsgType.TASK, "ldr:develop/core", "wkr:develop/core/alice",
                         work_item="W1/develop/core/K1", payload={"instructions": "x"})
    await rt.idle()
    view = await view_of(messenger)
    assert worker.calls == 2  # retried at once, on the new model
    assert rt.spec_for(ctx, "wkr:develop/core/alice").model == "backup-model"
    assert rt.spec_for(ctx, "ldr:develop/core").model == "backup-model"  # every agent of the provider moved
    assert math.isinf(rt.router.blocked["provider:gpt"]) and rt.health()["blocked_models"] == {"provider:gpt": "until restart"}
    error = next(e for e in view.of_type(MsgType.ERROR) if e.reply_to == task.id)
    assert error.payload["kind"] == "provider" and error.payload["moved_to"] == "backup-model"
    moved = next(e for e in view.of_type(MsgType.STATUS) if e.payload.get("kind") == "reassign")
    assert any(c.startswith("wkr:develop/core/alice: team-model -> backup-model") for c in moved.payload["changes"])
    assert "backup-model" in await rt.git.read_file(ctx.work_branch, REGISTRY_PATH)  # committed: a restart keeps it
    assert view.unacked_actionable() == [] and "gpt" not in rt._pauses
    await rt.stop()


async def test_an_exhausted_model_blocks_only_that_model(repo):
    rt, messenger, ctx = await staffed(repo)
    rt.handlers["wkr"] = Failing(ProviderExhausted("limit: 0 for this model", "gpt", "team-model", "model"))
    await rt.send("r1", MsgType.TASK, "ldr:develop/core", "wkr:develop/core/alice", work_item="W1/develop/core/K1")
    await rt.idle()
    assert set(rt.router.blocked) == {"team-model"} and rt.spec_for(ctx, "wkr:develop/core/alice").model == "backup-model"
    await rt.stop()


async def test_an_agent_with_nowhere_to_go_is_stopped_with_a_diagnosis_instead_of_losing_the_message(repo):
    """A refused key does not come back on its own: the message is not retried on a cooldown schedule (each
    step would repeat the refused call) but kept as a dead letter that names the problem and its remedies."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None, retry_backoff=[5.0])
    director = rt.handlers["director"] = Failing(
        ProviderExhausted("director: 401 invalid key", "fake", "claude-opus-5-5", "provider"))
    await rt.start()
    directive = await rt.send("r1", MsgType.DIRECTIVE, "user", "director",
                              payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    view = await view_of(messenger)
    error = view.of_type(MsgType.ERROR)[0]
    assert director.calls == 1 and [m.envelope.id for m in view.dead_letters()] == [directive.id]
    assert "fake" not in rt._pauses and math.isinf(rt.router.blocked["provider:fake"])
    assert error.payload["diagnosis"] == {"code": PROVIDER_REJECTED,
                                          "values": {"model": "claude-opus-5-5", "provider": "fake"}}
    assert error.payload["error"] == "director: 401 invalid key" and error.payload["retryable"] is False
    assert "모델 서비스(fake)가 요청을 거부했습니다" in error.summary and "자동 재시도를 중단했습니다" in error.summary
    # the operator saved a working key and picked "retry": a new attempt, and this time it works
    assert await rt.redeliver("r1", directive.id) == 1
    await rt.idle()
    view = await view_of(messenger)
    assert director.calls == 2 and view.dead_letters() == [] and view.unacked_actionable() == []
    await rt.stop()


def caused(exc: Exception, cause: Exception) -> Exception:
    """``exc`` as the executor raises it: ``from`` the provider's error."""
    exc.__cause__ = cause
    return exc


_OUTDATED = ("claude code error_during_execution: ['API Error: 400 Claude Code 2.1.251 does not support this model; "
             "version 2.1.290 or newer is required. Run 'claude update', or update the Claude desktop app, then try again.']")


async def test_a_failure_only_the_operator_can_resolve_stops_the_message_on_the_first_attempt(repo):
    """The failure this policy branch was written for: an outdated Claude Code was retried three times, 30 s
    apart, and then left as an English error. No retry can succeed before the update, so the first failure is
    the dead letter, and its record carries what the dashboard offers remedies for."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    director = rt.handlers["director"] = Failing(caused(AgentError(f"director failed: {_OUTDATED}"), LLMError(_OUTDATED)))
    await rt.start()
    directive = await rt.send("r1", MsgType.DIRECTIVE, "user", "director",
                              payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    view = await view_of(messenger)
    errors = view.of_type(MsgType.ERROR)
    assert director.calls == 1 and len(errors) == 1 and errors[0].reply_to == directive.id
    payload = errors[0].payload
    assert payload["kind"] == "handler" and payload["dead_letter"] is True and payload["retryable"] is False
    assert payload["diagnosis"] == {"code": CLAUDE_CODE_OUTDATED, "values": {"installed": "2.1.251", "required": "2.1.290"}}
    assert payload["error"] == f"director failed: {_OUTDATED}"  # the error as raised stays in the record
    assert errors[0].summary == (
        "director에서 DIRECTIVE 메시지를 처리하지 못했습니다. Claude Code 버전이 낮습니다. 이 PC에 설치된 Claude Code는 "
        "2.1.251입니다. 이 모델을 사용하려면 2.1.290 이상이 필요합니다. 다시 시도해도 결과가 같으므로 자동 재시도를 "
        "중단했습니다. 대시보드의 '조치 필요'에서 조치를 선택하세요.")
    assert [m.envelope.id for m in view.dead_letters()] == [directive.id] and view.pending() == []
    assert view.failures()[directive.id]["diagnosis"]["code"] == CLAUDE_CODE_OUTDATED
    assert await rt.resume_pending("r1") == 0  # a restart or a provider's return does not repeat it
    # after the remedy (the update) the operator has the message dispatched again
    assert await rt.redeliver("r1", directive.id) == 1
    await rt.idle()
    view = await view_of(messenger)
    assert director.calls == 2 and view.dead_letters() == [] and view.failures() == {}
    await rt.stop()


async def test_a_turn_limit_is_retried_whatever_the_last_words_of_the_agent_were(repo):
    """The error of a session that ran out of turns is worded from the session's result, which may hold what the
    agent wrote last. An agent that wrote about the code it works on ("... returns Invalid API key ...") has
    not met a refused key: the message is retried like any failed attempt instead of waiting for the operator."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    said = "claude code error_max_turns: The handler still returns Invalid API key for an expired token"
    limit = caused(TurnLimitReached(f"director did not submit a valid result within 10 turns ({said})"),
                   TurnLimitError(said))
    director = rt.handlers["director"] = Failing(limit)
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    view = await view_of(messenger)
    error = view.of_type(MsgType.ERROR)[0]
    assert director.calls == 2 and view.dead_letters() == [] and view.unacked_actionable() == []
    assert error.payload["retryable"] is True and "diagnosis" not in error.payload
    await rt.stop()


async def test_a_rejected_claude_code_login_is_stopped_instead_of_cooling_down(repo):
    """Claude Code reports a rejected login as a retryable failure; once the turn's own retries are spent the
    provider is not parked on a schedule that cannot help, the message waits for the operator to log in."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None, retry_backoff=[5.0])
    login = TransientLLMError("claude code error_during_execution: ['Not logged in · Please run /login']")
    director = rt.handlers["director"] = Failing(
        caused(ProviderUnavailable(f"provider fake kept failing: {login}", "fake", model="claude-opus-5-5"), login))
    await rt.start()
    directive = await rt.send("r1", MsgType.DIRECTIVE, "user", "director",
                              payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    view = await view_of(messenger)
    error = view.of_type(MsgType.ERROR)[0]
    assert director.calls == 1 and "fake" not in rt._pauses
    assert [m.envelope.id for m in view.dead_letters()] == [directive.id]
    assert error.payload["diagnosis"]["code"] == CLAUDE_CODE_LOGIN and "claude auth login" in error.summary
    await rt.stop()


async def test_a_provider_that_keeps_failing_still_cools_down_and_is_reported_in_the_operators_words(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None, retry_backoff=[5.0])
    busy = TransientLLMError("503 overloaded")
    director = rt.handlers["director"] = Failing(
        caused(ProviderUnavailable(f"provider fake kept failing: {busy}", "fake", model="claude-opus-5-5"), busy))
    await rt.start()
    directive = await rt.send("r1", MsgType.DIRECTIVE, "user", "director",
                              payload={"instruction": "x", "base_branch": "main"})
    pause = await until(lambda: rt._pauses.get("fake"))
    view = await view_of(messenger)
    error = view.of_type(MsgType.ERROR)[0]
    assert director.calls == 1 and pause.kind == "retry" and view.dead_letters() == []
    assert [m.envelope.id for m in view.pending()] == [directive.id]
    assert error.payload["kind"] == "provider" and error.payload["retryable"] is True and "diagnosis" not in error.payload
    assert error.summary == ("director에서 DIRECTIVE 메시지를 처리하지 못했습니다. 모델 서비스가 응답하지 않습니다. 서버 "
                             "과부하나 네트워크 문제로 모델 호출이 여러 번 실패했습니다. 메시지는 대기 상태로 남아 있으며 "
                             "잠시 뒤 자동으로 다시 시도합니다.")
    await rt.stop()


async def test_a_manager_whose_model_left_the_catalog_does_not_break_the_reassignment(repo):
    """PR #14 review: a registry can name a model that ``.adw/models.yaml`` no longer lists. A Manager on such a
    model with nothing to move to made ``reassign_blocked`` raise ``KeyError`` while a failed handler was being
    dealt with, which skipped the report, the retry and the dead letter."""
    rt, messenger, ctx = await staffed(repo)
    org = copy.deepcopy(ctx.org)
    assert not org.is_single_department_division(org.department("develop").division)
    org.department("develop").manager.model = "retired-model"
    rt.router.block(model="dept-model")  # nothing left in the Manager tier
    rt.router.block(model="team-model")
    changes = rt.router.reassign_blocked(org)
    assert org.department("develop").manager.model == "retired-model"  # stays: it waits like any stuck agent
    assert "wkr:develop/core/alice: team-model -> backup-model" in changes

    # whatever the dry run raises, the failed message is still reported and stays pending
    def broken(org):
        raise KeyError("model retired-model is not in the catalog")

    rt.router.reassign_blocked = broken
    assert await rt._move_agents("r1", "team-model is blocked") == []
    worker = rt.handlers["wkr"] = Failing(ProviderExhausted("limit: 0 for this model", "gpt", "team-model", "model"))
    task = await rt.send("r1", MsgType.TASK, "ldr:develop/core", "wkr:develop/core/alice", work_item="W1/develop/core/K1")

    async def reported():
        return any(e.reply_to == task.id for e in (await view_of(messenger)).of_type(MsgType.ERROR))

    await until(reported)
    view = await view_of(messenger)
    assert worker.calls == 1 and [m.envelope.id for m in view.unacked_actionable()] == [task.id]
    await rt.stop()


async def test_a_long_wait_named_by_the_provider_moves_the_agents_off_that_model(repo):
    rt, messenger, ctx = await staffed(repo)
    worker = rt.handlers["wkr"] = Failing(
        ProviderUnavailable("provider gpt asked to retry in 12240s", "gpt", model="team-model", retry_after=12240.0))
    await rt.send("r1", MsgType.TASK, "ldr:develop/core", "wkr:develop/core/alice", work_item="W1/develop/core/K1")
    await rt.idle()
    assert worker.calls == 2 and rt.spec_for(ctx, "wkr:develop/core/alice").model == "backup-model"
    assert 12000 < rt.router.blocked["team-model"] - time.time() <= 12240 and "gpt" not in rt._pauses
    await rt.stop()


async def test_without_failover_the_provider_is_parked_for_the_wait_it_named(repo):
    rt, messenger, ctx = await staffed(repo, retry_backoff=[1.0])
    rt.cfg.workflow.failover_after_minutes = 0
    worker = rt.handlers["wkr"] = Failing(
        ProviderUnavailable("provider gpt asked to retry in 12240s", "gpt", model="team-model", retry_after=12240.0))
    await rt.send("r1", MsgType.TASK, "ldr:develop/core", "wkr:develop/core/alice", work_item="W1/develop/core/K1")
    await until(lambda: rt._pauses.get("gpt"))
    assert worker.calls == 1 and rt.spec_for(ctx, "wkr:develop/core/alice").model == "team-model"
    assert 12000 < rt._pauses["gpt"].until - time.time() <= 12240  # not the one-minute schedule step
    assert rt.health()["paused_until"]["r1"] == rt.health()["pauses"][0]["until"]
    await rt.stop()


def test_the_router_passes_over_blocked_models_and_forgets_expired_blocks():
    from src.domain.org import ModelRequirement
    from src.llm.router import ModelRouter, NoEligibleModel

    router = ModelRouter(catalog(), {"fake", "gpt"}, "claude-opus-5-5")
    req = ModelRequirement()
    assert router.select(req, 85).model == "team-model"
    router.block(model="team-model", until=time.time() + 60)
    assert router.select(req, 85).model == "backup-model" and not router.usable("team-model")
    router.block(provider="fake")
    assert router.select(req, 85).model in ("team-model", "backup-model")  # nothing usable: still an answer
    with pytest.raises(NoEligibleModel):
        router.select(req, 85, usable_only=True)
    router.blocked["team-model"] = time.time() - 1
    assert router.usable("team-model") and "team-model" not in router.blocked


# ---------------------------------------------------------------------------- the executor
def executor(provider, **kw) -> AgentExecutor:
    cat = ModelCatalog([ModelInfo(id="m", provider="p", performance_score=50, price_in=1, price_out=2)])
    return AgentExecutor({"p": provider}, cat, max_turns=kw.pop("max_turns", 12), retry_delays=(0, 0), **kw)


async def test_a_short_retry_hint_stretches_the_delay_and_a_long_one_ends_the_turn():
    ex = executor(FakeProvider(lambda *_: "x", "p"))
    assert ex._retry_delay(0, "p", TransientLLMError("429", retry_after=0.25)) == 0.25
    assert ex._retry_delay(0, "p", TransientLLMError("529")) == 0
    with pytest.raises(ProviderUnavailable) as info:
        ex._retry_delay(0, "p", TransientLLMError("quota exceeded, retry in 12240s", retry_after=12240.0), model="m")
    assert info.value.retry_after == 12240.0 and info.value.model == "m" and info.value.provider == "p"
    with pytest.raises(ProviderUnavailable) as info:  # the attempts are spent: the hint still travels on
        ex._retry_delay(2, "p", TransientLLMError("429", retry_after=30.0))
    assert info.value.retry_after == 30.0


async def test_provider_outcomes_reach_the_runtime_as_their_own_errors():
    class Raises(FakeProvider):
        def __init__(self, error):
            super().__init__(lambda *_: "x", "p")
            self.error = error

        async def complete(self, request):
            raise self.error

    with pytest.raises(ProviderExhausted) as info:
        await executor(Raises(ProviderExhaustedError("403", scope="model"))).run(
            agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert (info.value.provider, info.value.model, info.value.scope) == ("p", "m", "model")
    with pytest.raises(ProviderUnavailable) as info:
        await executor(Raises(TransientLLMError("quota", retry_after=7200))).run(
            agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert info.value.retry_after == 7200 and info.value.model == "m"
    with pytest.raises(TurnLimitReached) as info:  # never submits
        await executor(FakeProvider(lambda *_: "thinking", "p"), max_turns=3).run(
            agent="a", model="m", system="s", prompt="p", output=ReviewDecision)
    assert info.value.usage.input_tokens == 300


def test_the_tool_loop_guard_blocks_repeats_until_a_file_changes():
    guard = ToolLoopGuard(repeat_limit=3, idle_limit=4, writable=True)
    args = {"pattern": "*"}
    assert [guard.block("list_files", args) for _ in range(3)] == [None, None, None]
    assert "already made 3 times" in guard.block("list_files", args) and guard.blocked == 1
    assert guard.block("list_files", {"pattern": "src/*"}) is None  # other arguments: another call
    assert guard.block("submit", {}) is None and guard.block("submit", {}) is None
    assert guard.note("write_file", is_error=False) == ""  # a change: the same call may tell something new
    assert guard.block("list_files", args) is None
    # exploring without changing anything: one note at the limit, then every 15 calls
    notes = [guard.note("read_file", is_error=False) for _ in range(20)]
    assert [i for i, n in enumerate(notes) if n] == [3, 18] and "4 calls in a row" in notes[3]
    assert ToolLoopGuard(3, 4, writable=False).note("read_file", False) == ""  # reviewers only read
    off = ToolLoopGuard(0, 0, writable=True)
    assert [off.block("list_files", args) for _ in range(9)] == [None] * 9


async def test_a_turn_that_keeps_repeating_one_call_is_ended_early(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    box = ToolBox("wkr:x", fs_tools(tmp_path, writable=True))
    provider = FakeProvider(lambda *_: [("list_files", {"pattern": "*"})], "p")
    with pytest.raises(TurnLimitReached, match="kept repeating the same tool call"):
        await executor(provider, max_turns=40).run(agent="a", model="m", system="s", prompt="p",
                                                   output=ReviewDecision, toolbox=box)
    assert len(provider.calls) == 8  # three real calls, five blocked ones; not all 40 steps
    last = provider.calls[-1].messages[-1]
    assert last.is_error and "already made" in last.content


async def test_a_retried_session_starts_with_a_fresh_tool_loop_guard(tmp_path):
    """PR #14 review: a loop provider's retry is a new session that knows none of the earlier tool results, so the
    calls of the failed attempts must not count as repeats and block its first look at the worktree."""
    (tmp_path / "a.py").write_text("x = 1\n")
    box = ToolBox("wkr:x", fs_tools(tmp_path, writable=True))
    results: list[tuple[int, str, bool]] = []

    class TwoLooksPerSession(AgentLoopProvider):
        name = "p"
        attempts = 0

        async def run_agent(self, *, handlers, done, **_):
            self.attempts += 1
            by_name = {h.spec.name: h for h in handlers}
            for _ in range(2):
                text, is_error = await by_name["list_files"].call({"pattern": "*"})
                results.append((self.attempts, text, is_error))
            if self.attempts < 3:
                raise TransientLLMError("529 overloaded")
            await by_name["submit"].call({"verdict": "APPROVE", "comments": "ok"})
            return AgentLoopOutcome(usage=TokenUsage(1, 1))

    provider = TwoLooksPerSession()
    run = executor(provider, tool_repeat_limit=3, tool_idle_limit=0)
    decision, _ = await run.run(agent="a", model="m", system="s", prompt="p", output=ReviewDecision, toolbox=box)
    assert decision.verdict == "APPROVE" and provider.attempts == 3
    assert [(attempt, is_error) for attempt, _, is_error in results] == [(n, False) for n in (1, 1, 2, 2, 3, 3)]
    assert all("a.py" in text for _, text, _ in results)

    # within one session the limit still holds
    class OneSession(AgentLoopProvider):
        name = "p"

        async def run_agent(self, *, handlers, done, **_):
            by_name = {h.spec.name: h for h in handlers}
            seen = [await by_name["list_files"].call({"pattern": "*"}) for _ in range(5)]
            assert [is_error for _, is_error in seen] == [False, False, False, True, True]
            await by_name["submit"].call({"verdict": "APPROVE", "comments": "ok"})
            return AgentLoopOutcome(usage=TokenUsage(1, 1))

    await executor(OneSession(), tool_repeat_limit=3, tool_idle_limit=0).run(
        agent="a", model="m", system="s", prompt="p", output=ReviewDecision, toolbox=box)


# ---------------------------------------------------------------------------- budget questions and cancellation
async def test_mailboxes_reaching_the_budget_together_ask_once(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None, budget=1.0)
    rt.handlers["director"] = Stub()
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    ctx = await rt.context("r1")
    await rt.send("r1", MsgType.STATUS, "runtime", "log", usage=Usage(usd=1.5))
    real_view = rt.view

    async def slow_view(run):
        view = await real_view(run)
        await asyncio.sleep(0.01)  # both callers have read "no open question" before either asks
        return view

    rt.view = slow_view
    outcomes = await asyncio.gather(*[rt._check_budget(ctx) for _ in range(4)], return_exceptions=True)
    rt.view = real_view
    assert all(isinstance(o, BudgetPaused) for o in outcomes)
    assert len((await view_of(messenger)).open_questions(kind="budget")) == 1
    await rt.stop()


async def test_the_budget_leaves_out_the_cost_of_turns_on_a_subscription_login(repo):
    """A subscription is not billed by the token. The estimated cost of its turns stays in the history, but it is
    what an API key was billed that stops a run at its budget."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None, budget=1.0)
    rt.handlers["director"] = Stub()
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    ctx = await rt.context("r1")
    await rt.send("r1", MsgType.STATUS, "runtime", "log", usage=Usage(usd=5.0, subscription_usd=5.0))
    await rt._check_budget(ctx)  # five times the budget in estimates, nothing billed: the next turn runs
    view = await view_of(messenger)
    assert view.total_usage().usd == 5.0 and view.total_usage().billed_usd == 0.0
    assert view.open_questions(kind="budget") == []
    await rt.send("r1", MsgType.STATUS, "runtime", "log", usage=Usage(usd=1.5))
    with pytest.raises(BudgetPaused):
        await rt._check_budget(ctx)
    question = (await view_of(messenger)).open_questions(kind="budget")[0]
    assert (question.payload["spent_usd"], question.payload["limit_usd"]) == (1.5, 1.0)  # the billed part alone
    assert "$1.50 of $1.00" in question.summary
    await rt.stop()


async def test_one_budget_approval_answers_every_open_budget_question(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    rt.handlers["director"] = Stub()
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    for _ in range(2):  # a ledger written before the lock existed
        await rt.send("r1", MsgType.QUESTION, "director", "user", payload={"kind": "budget", "limit_usd": 60})
    await rt.answer("r1", "approved", 30.0)
    await rt.idle()
    view = await view_of(messenger)
    assert view.open_questions() == [] and view.approved_budget_increase() == 30.0
    await rt.stop()


async def test_cancelling_a_run_stops_its_turn_in_progress_and_its_cooldowns(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    started, finished = asyncio.Event(), []

    class InTurn:
        async def handle(self, env):
            current = runtime_module._CURRENT.get()
            rt._in_llm.add(current.id)  # what Runtime.llm() does around the executor call
            started.set()
            await asyncio.sleep(30)
            finished.append(env.id)

    class Director:
        async def handle(self, env):
            return None

    rt.handlers["mgr"], rt.handlers["director"] = InTurn(), Director()
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    order = await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    await asyncio.wait_for(started.wait(), 5)
    rt._pause_at("fake", time.time() + 600, "retry", 1, "r1")
    began = time.monotonic()
    await rt.cancel("r1")
    await rt.idle()
    assert time.monotonic() - began < 5 and finished == []  # the turn was stopped, not waited for
    view = await view_of(messenger)
    assert view.unacked_actionable() == [] and view.of_type(MsgType.ERROR) == []
    assert next(m for m in view.messages if m.envelope.id == order.id).acked
    assert "fake" not in rt._pauses  # the cooldown only that run waited for is gone with it
    await rt.stop()


async def test_a_cancelled_run_takes_no_further_model_turn(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    rt.handlers["director"] = Stub()
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    ctx = await rt.context("r1")
    await rt.cancel("r1")
    from src.orchestration.context import RunCancelled
    with pytest.raises(RunCancelled):
        await rt._check_budget(ctx)
    await rt.stop()


# ---------------------------------------------------------------------------- configuration
def test_a_provider_can_be_disabled_without_removing_it(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert ProviderConfig(kind="openai_compat", api_key_env="OPENAI_API_KEY").available()
    assert not ProviderConfig(kind="openai_compat", api_key_env="OPENAI_API_KEY", enabled=False).available()
    (tmp_path / ".adw").mkdir()
    (tmp_path / ".adw/config.yaml").write_text(
        "project: demo\nmodels:\n  providers:\n    openai:\n      kind: openai_compat\n"
        "      api_key_env: OPENAI_API_KEY\n      enabled: false\n")
    cfg = AdwConfig.load(tmp_path)
    assert not cfg.models.providers["openai"].available() and "gemini" in cfg.models.providers


# ---------------------------------------------------------------------------- provider adapters
def _openai_error(cls, status: int, body: dict, headers: dict | None = None):
    response = httpx.Response(status, request=httpx.Request("POST", "https://api.example/v1/chat/completions"),
                              headers=headers or {})
    return cls("error", response=response, body=body)


async def _complete_raising(error):
    async def create(**_):
        raise error

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    provider = OpenAICompatProvider("openai", "k", client=client)
    await provider.complete(CompletionRequest(model="m", system="s", messages=[ChatMessage(role="user", content="p")],
                                              tools=[]))


async def test_openai_errors_that_no_retry_clears_are_not_transient():
    with pytest.raises(ProviderExhaustedError) as info:  # the account has no credit: a 429 that is not a rate limit
        await _complete_raising(_openai_error(openai.RateLimitError, 429, {"code": "insufficient_quota"}))
    assert info.value.scope == "provider"
    with pytest.raises(ProviderExhaustedError):  # xAI without credits answers 403
        await _complete_raising(_openai_error(openai.PermissionDeniedError, 403, {"code": "permission-denied"}))
    with pytest.raises(ProviderExhaustedError) as info:
        await _complete_raising(_openai_error(openai.NotFoundError, 404, {"code": "model_not_found"}))
    assert info.value.scope == "model"
    with pytest.raises(TransientLLMError) as info:  # a real rate limit says how long to wait
        await _complete_raising(_openai_error(openai.RateLimitError, 429, {"code": "rate_limit_exceeded"},
                                              {"retry-after": "12"}))
    assert info.value.retry_after == 12.0


def test_gemini_errors_carry_the_wait_or_are_final():
    daily = ("429 RESOURCE_EXHAUSTED. {'error': {'message': 'You exceeded your current quota. Please retry in "
             "12240.5s.', 'details': [{'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '12240s'}]}}")
    error = classify_api_error(429, daily)
    assert isinstance(error, TransientLLMError) and error.retry_after == 12240.0
    minute = classify_api_error(429, "429 ... Please retry in 11.2s.")
    assert isinstance(minute, TransientLLMError) and minute.retry_after == 11.2
    none = classify_api_error(429, "429 ... quota exceeded for metric ... limit: 0, model: gemini-x. Please retry in 35040s.")
    assert isinstance(none, ProviderExhaustedError) and none.scope == "model"
    assert classify_api_error(403, "PERMISSION_DENIED").scope == "provider"
    assert classify_api_error(400, "API key not valid. Please pass a valid API key.").scope == "provider"
    assert classify_api_error(404, "models/x is not found").scope == "model"
    assert isinstance(classify_api_error(502, "bad gateway"), TransientLLMError)
    assert classify_api_error(400, "invalid argument") is None


async def _claude(script):
    sdk, _ = fake_sdk(script)
    provider = ClaudeCodeProvider(sdk=sdk)
    return await provider.run_agent(model="m", system="s", prompt="p", handlers=[], effort=None, max_turns=5,
                                    done=lambda: False)


async def test_a_claude_code_session_that_breaks_outside_the_model_is_retried():
    async def killed(rec, n):
        raise RuntimeError("Command failed with exit code 143")

    with pytest.raises(TransientLLMError, match="exit code 143"):
        await _claude(killed)

    async def handshake(rec, n):
        raise Exception("Control request timeout: initialize")

    with pytest.raises(TransientLLMError, match="Control request timeout"):
        await _claude(handshake)

    async def login(rec, n):
        return [result(is_error=True, subtype="error_during_execution", api_error_status=401, result="Invalid API key")]

    with pytest.raises(TransientLLMError, match="Invalid API key"):
        await _claude(login)


async def test_claude_code_names_the_turn_limit():
    async def max_turns(rec, n):
        return [result(is_error=True, subtype="error_max_turns", result="")]

    with pytest.raises(TurnLimitError) as info:
        await _claude(max_turns)
    assert info.value.usage.input_tokens == 10 and info.value.usd == 0.001


def test_the_claude_code_provider_is_available_through_the_cli_bundled_in_the_sdk(monkeypatch):
    """A systemd service runs with a PATH that lacks ~/.local/bin, where the Claude Code installer puts `claude`.
    The runtime calls Claude through the CLI that claude-agent-sdk ships, so that one makes the provider usable."""
    import src.paths as paths

    monkeypatch.setattr(paths.shutil, "which", lambda name: None)
    provider = ProviderConfig(kind="claude_code")
    monkeypatch.setattr(paths, "bundled_claude_cli", lambda: None)
    assert not provider.available() and paths.claude_cli() is None
    assert paths.claude_cli("/opt/claude") == "/opt/claude"  # the configured path is not looked up
    monkeypatch.setattr(paths, "bundled_claude_cli", lambda: "/sdk/_bundled/claude")
    assert provider.available() and paths.claude_cli() == "/sdk/_bundled/claude"

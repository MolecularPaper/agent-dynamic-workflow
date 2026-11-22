"""Provider pauses: a usage limit or a cooldown holds back one provider's agents, the others keep working;
pauses survive a restart through the run's history; an explicit resume lifts a cooldown."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime

import adw.orchestration.runtime as runtime_module
from adw.agents.executor import ProviderUnavailable, UsageLimitReached
from adw.domain.envelope import MsgType
from adw.domain.work import RunView
from adw.llm.base import TransientLLMError
from adw.llm.catalog import ModelCatalog, ModelInfo
from adw.llm.fake_provider import FakeProvider
from adw.messaging.memory_transport import InMemoryMessenger
from adw.orchestration.runtime import ProviderPause
from tests.conftest import ColdCacheMessenger, build_runtime


def two_provider_catalog() -> ModelCatalog:
    """Management and Managers on ``fake``; Planners, Leaders and Workers (medium quality) on ``gpt``."""
    return ModelCatalog([
        ModelInfo(id="claude-opus-5-5", provider="fake", performance_score=95, price_in=5, price_out=25,
                  supports_effort=True, context=1_000_000, domains=["general"]),
        ModelInfo(id="dept-model", provider="fake", performance_score=85, price_in=2, price_out=10,
                  context=200_000, domains=["general"]),
        ModelInfo(id="team-model", provider="gpt", performance_score=70, price_in=1, price_out=5,
                  context=200_000, domains=["general"]),
    ])


def two_providers(repo, **kw):
    built = build_runtime(repo, lambda *_: None, extra_providers={"gpt": FakeProvider(lambda *_: None, "gpt")},
                          catalog=two_provider_catalog(), **kw)
    built[0].handlers["director"] = Stub()  # the DIRECTIVE of _start_run is taken without an LLM turn
    return built


class Stub:
    def __init__(self) -> None:
        self.seen: list[str] = []

    async def handle(self, env):
        self.seen.append(env.to)


async def _history(messenger, run: str):
    return {m.envelope.id: m for m in await messenger.history(run)}


async def _start_run(rt, run: str = "r1"):
    await rt.send(run, MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})


async def test_a_paused_provider_holds_only_its_own_agents(repo):
    rt, messenger, _, _ = two_providers(repo)
    stub = Stub()
    rt.handlers["director"] = rt.handlers["mgr"] = rt.handlers["pln"] = stub
    rt._pauses["fake"] = ProviderPause(provider="fake", kind="usage_limit", until=time.time() + 3600)
    await _start_run(rt)
    await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    for stored in (await _history(messenger, "r1")).values():  # the directive and the order (fake), the plan (gpt)
        await rt._process(stored)
    assert stub.seen == ["pln:develop"]  # the planner runs on gpt: not held back by the fake pause
    health = rt.health()
    assert list(health["usage_limits"]) == ["fake"] and health["usage_limit_until"] == health["usage_limits"]["fake"]
    assert health["pauses"] == [{"provider": "fake", "kind": "usage_limit", "until": health["usage_limits"]["fake"],
                                 "attempt": 0, "runs": ["r1"]}]
    assert health["paused_runs"] == ["r1"]
    pending = RunView(await messenger.history("r1")).unacked_actionable()
    assert [m.envelope.to for m in pending] == ["director", "mgr:develop"]
    cancel = await rt.send("r1", MsgType.CANCEL, "user", "director")
    await rt._process((await _history(messenger, "r1"))[cancel.id])
    assert stub.seen == ["pln:develop", "director"]  # a CANCEL passes a pause


async def test_a_usage_limit_of_one_provider_resumes_after_its_reset(repo):
    rt, messenger, _, _ = two_providers(repo)
    rt.limit_resume_margin = 0.0
    calls: list[str] = []

    class Limited:
        async def handle(self, env):
            calls.append(env.to)
            if len(calls) == 1:
                # long enough for the planner's message to be handled inside the pause on a slow machine too
                # (0.2 s was over before that on the 1 GB test host, and the retry came first)
                raise UsageLimitReached("limit", resets_at=time.time() + 2.0, provider="fake")

    rt.handlers["mgr"] = rt.handlers["pln"] = Limited()
    await rt.start()
    await _start_run(rt)
    await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    for _ in range(1000):  # the manager fails first and pauses fake
        if "fake" in rt._pauses:
            break
        await asyncio.sleep(0.01)
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    for _ in range(400):
        await asyncio.sleep(0.05)
        if len(calls) == 3 and not RunView(await messenger.history("r1")).unacked_actionable():
            break
    await rt.stop()
    assert calls == ["mgr:develop", "pln:develop", "mgr:develop"]  # gpt went on during the pause; fake retried after
    status = [e for e in RunView(await messenger.history("r1")).of_type(MsgType.STATUS) if e.payload.get("kind") == "usage_limit"]
    assert len(status) == 1 and status[0].payload["provider"] == "fake" and status[0].to == "user"
    assert rt.health()["pauses"] == [] and rt.health()["paused_runs"] == []


def _flaky(handler_calls: list[float], failures: int):
    class Flaky:
        async def handle(self, env):
            handler_calls.append(time.monotonic())
            if len(handler_calls) <= failures:
                try:
                    raise TransientLLMError("429 rate limited")
                except TransientLLMError as exc:
                    raise ProviderUnavailable("provider gpt kept failing: 429", "gpt") from exc
    return Flaky()


async def test_a_provider_that_keeps_failing_is_retried_after_a_growing_cooldown(repo):
    rt, messenger, _, _ = two_providers(repo, retry_backoff=[0.001, 0.002])  # 0.06 s, then 0.12 s
    calls: list[float] = []
    rt.handlers["pln"] = _flaky(calls, failures=2)
    await rt.start()
    await _start_run(rt)
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    for _ in range(100):
        await asyncio.sleep(0.05)
        if len(calls) == 3 and not RunView(await messenger.history("r1")).unacked_actionable():
            break
    await rt.stop()
    assert len(calls) == 3 and calls[1] - calls[0] >= 0.05 and calls[2] - calls[1] >= 0.1
    view = RunView(await messenger.history("r1"))
    errors = view.of_type(MsgType.ERROR)
    assert len(errors) == 2 and all(e.payload["retryable"] and "automatically" in e.summary for e in errors)
    retries = [e for e in view.of_type(MsgType.STATUS) if e.payload.get("kind") == "retry"]
    assert [(e.payload["provider"], e.payload["attempt"]) for e in retries] == [("gpt", 1), ("gpt", 2)]
    assert retries[0].to == "log" and retries[0].payload["message_id"] and "429" in retries[0].payload["error"]
    assert not view.unacked_actionable() and rt.health()["pauses"] == []


async def test_without_a_backoff_schedule_the_message_waits_for_resume(repo):
    rt, messenger, _, _ = two_providers(repo)  # retry_backoff defaults to [] in the tests
    calls: list[float] = []
    rt.handlers["pln"] = _flaky(calls, failures=1)
    await rt.start()
    await _start_run(rt)
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    await rt.idle()
    view = RunView(await messenger.history("r1"))
    assert len(calls) == 1 and "/adw resume" in view.of_type(MsgType.ERROR)[0].summary
    assert [m.envelope.to for m in view.unacked_actionable()] == ["pln:develop"] and rt.health()["pauses"] == []
    assert await rt.resume("r1") == 1
    await rt.idle()
    await rt.stop()
    assert len(calls) == 2 and not RunView(await messenger.history("r1")).unacked_actionable()


async def test_an_explicit_resume_lifts_a_cooldown_but_not_a_usage_limit(repo):
    rt, messenger, _, _ = two_providers(repo, retry_backoff=[10])  # ten minutes
    calls: list[float] = []
    rt.handlers["pln"] = _flaky(calls, failures=1)
    await rt.start()
    await _start_run(rt)
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    await rt.idle()
    assert len(calls) == 1 and rt.health()["pauses"][0]["kind"] == "retry"
    assert await rt.resume("r1") == 1  # the operator asked: retry now, the cooldown is lifted
    await rt.idle()
    assert len(calls) == 2 and rt.health()["pauses"] == []
    rt._pause_at("gpt", time.time() + 3600, "usage_limit", 0, "r1")
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W2/develop")
    await rt.idle()
    assert await rt.resume("r1") == 1 and len(calls) == 2  # a plan limit is the provider's clock, not ours
    await rt.idle()
    assert len(calls) == 2 and rt.health()["pauses"][0]["kind"] == "usage_limit"
    await rt.stop()


async def test_the_operator_can_end_a_usage_limit_pause_that_the_provider_set_for_later(repo):
    """The third test run's provider said its plan limit would last 55 more hours. The limit was reset after
    eight. A resume left the pause in place (the reset time is the provider's), a restart armed it again from the
    run's history, and nothing short of editing the ledger could tell the runtime that the limit was gone."""
    rt, messenger, _, _ = two_providers(repo)
    seen: list[str] = []
    limited = {"until": time.time() + 55 * 3600}

    class Planner:
        async def handle(self, env):
            seen.append(env.work_item)
            if limited["until"]:
                raise UsageLimitReached("limit", resets_at=limited["until"], provider="gpt")

    rt.handlers["pln"] = Planner()
    await rt.start()
    await _start_run(rt)
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    await rt.idle()
    assert seen == ["W1/develop"] and rt.health()["pauses"][0]["kind"] == "usage_limit"
    assert await rt.resume("r1") == 1  # an ordinary resume: the pause stays
    await rt.idle()
    assert seen == ["W1/develop"] and rt.health()["paused_runs"] == ["r1"]
    # the operator says the limit is gone, and it is still there: one turn meets it, the provider waits again
    assert "re-dispatched 1 pending" in await rt.resume_command("r1", lift_limit=True)
    await rt.idle()
    assert seen == ["W1/develop"] * 2 and rt.health()["pauses"][0]["kind"] == "usage_limit"
    # the limit really is gone: the turn runs and nothing waits
    limited["until"] = 0
    await rt.resume("r1", lift_limit=True)
    await rt.idle()
    assert seen == ["W1/develop"] * 3 and rt.health()["pauses"] == [] and rt.health()["paused_runs"] == []
    view = RunView(await messenger.history("r1"))
    lifts = [e for e in view.of_type(MsgType.STATUS) if e.payload.get("kind") == "usage_limit_lifted"]
    assert len(lifts) == 2 and lifts[0].to == "user" and lifts[0].payload["provider"] == "gpt"
    assert "lifted the usage-limit pause of provider gpt" in lifts[0].summary
    await rt.stop()
    # a restart: the lifted pauses are not armed again from the history; one recorded after the last lift is
    rt2, _, _, _ = two_providers(repo, messenger=messenger)
    rt2.handlers["pln"] = rt2.handlers["mgr"] = Stub()
    await rt2.start()
    await rt2.idle()
    assert rt2.health()["pauses"] == []
    await rt2.stop()
    later = datetime.fromtimestamp(time.time() + 3600, UTC).isoformat()
    await rt2.send("r1", MsgType.STATUS, "runtime", "user", summary="limit",
                   payload={"kind": "usage_limit", "provider": "gpt", "resumes_at": later})
    rt3, _, _, _ = two_providers(repo, messenger=messenger)
    rt3.handlers["pln"] = rt3.handlers["mgr"] = Stub()
    await rt3.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W2/develop")
    await rt3.start()
    await rt3.idle()
    assert [p["provider"] for p in rt3.health()["pauses"]] == ["gpt"]
    await rt3.stop()


async def test_pauses_recorded_in_the_history_are_restored_at_start(repo):
    rt, messenger, _, _ = two_providers(repo)
    messenger.deliver = False  # the first process posts and dies before processing anything
    await _start_run(rt)
    await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    # Far enough ahead for the second runtime to start inside the pause on a loaded machine too (with 0.6 s the
    # third test run's host was sometimes past it, and nothing was left to restore); fractional seconds kept.
    resumes_at = datetime.fromtimestamp(time.time() + 3.0, UTC).isoformat()
    await rt.send("r1", MsgType.STATUS, "runtime", "user", summary="limit",
                  payload={"kind": "usage_limit", "resumes_at": resumes_at})  # an older record: no provider
    past = datetime.fromtimestamp(time.time() - 60, UTC).isoformat()
    await rt.send("r1", MsgType.STATUS, "runtime", "log", summary="retry",
                  payload={"kind": "retry", "provider": "gpt", "attempt": 2, "resumes_at": past})
    # the process restarts: a new runtime over the same history
    rt2, _, _, _ = two_providers(repo, messenger=messenger)
    stub2 = Stub()
    rt2.handlers["mgr"] = rt2.handlers["pln"] = stub2
    await rt2.start()
    await rt2.idle()
    # fake (the management provider of the older record) waits; gpt's cooldown is over: dispatched at once
    assert stub2.seen == ["pln:develop"] and list(rt2._pauses) == ["fake"] and rt2._pauses["fake"].runs == {"r1"}
    for _ in range(200):
        await asyncio.sleep(0.05)
        if stub2.seen == ["pln:develop", "mgr:develop"]:
            break
    await rt2.stop()
    assert stub2.seen == ["pln:develop", "mgr:develop"] and rt2.errors == []


async def test_auto_resume_skips_finished_runs_and_never_double_enqueues(repo):
    rt, messenger, _, _ = two_providers(repo)
    messenger.deliver = False  # the first process posts and dies before processing anything
    await _start_run(rt, "r1")
    await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    await _start_run(rt, "r2")
    await rt.send("r2", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    await rt.send("r2", MsgType.FINAL_REPORT, "director", "user", summary="done", payload={"title": "t"})
    rt2, _, _, _ = two_providers(repo, messenger=messenger)
    stub2 = Stub()
    rt2.handlers["mgr"] = stub2
    await rt2.start()
    await rt2.idle()
    assert stub2.seen == ["mgr:develop"]  # r1 only: a finished run is never re-run
    assert "r1" in rt2.health()["loaded_runs"]
    order = await rt2.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W2/develop")
    stored = (await _history(messenger, "r1"))[order.id]
    await rt2.idle()
    for _ in range(3):
        rt2._enqueue(stored)  # resume paths may overlap: the message is processed once
    await rt2.idle()
    await rt2.stop()
    assert stub2.seen.count("mgr:develop") == 2


async def test_stop_cancels_the_pause_timers(repo):
    rt, _, _, _ = two_providers(repo)
    await rt.start()
    pause = rt._pause_at("fake", time.time() + 100, "retry", 1, "r1")
    assert pause.timer is not None and not pause.timer.cancelled()
    await rt.stop()
    assert pause.timer.cancelled()


async def test_a_spent_retry_record_is_not_re_armed_but_a_live_one_is(repo):
    rt, messenger, _, _ = two_providers(repo)
    messenger.deliver = False
    ahead = datetime.fromtimestamp(time.time() + 600, UTC).isoformat()
    for run in ("r1", "r2"):
        await _start_run(rt, run)
        plan = await rt.send(run, MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
        await rt.send(run, MsgType.STATUS, "runtime", "log", summary="retry", payload={
            "kind": "retry", "provider": "gpt", "attempt": 3, "resumes_at": ahead, "message_id": plan.id})
        if run == "r1":
            await messenger.ack(run, plan.id)  # the operator resumed and the turn succeeded before the restart
    rt2, _, _, _ = two_providers(repo, messenger=messenger)
    stub = Stub()
    rt2.handlers["pln"] = stub
    await rt2.start()
    await rt2.idle()
    # r1's record is spent (its message is acked): no pause from it; r2's message is still pending: gpt waits
    assert list(rt2._pauses) == ["gpt"] and rt2._pauses["gpt"].runs == {"r2"} and rt2._pauses["gpt"].attempt == 3
    assert stub.seen == []
    await rt2.stop()


async def test_a_failed_re_dispatch_is_retried_by_a_new_timer(repo, monkeypatch):
    monkeypatch.setattr(runtime_module, "RESUME_RETRY_SECONDS", 0.1)
    rt, messenger, _, _ = two_providers(repo)
    stub = Stub()
    rt.handlers["pln"] = stub
    original = rt.resume_pending
    failures = {"n": 0}

    async def flaky(run: str) -> int:
        if failures["n"] == 0:
            failures["n"] += 1
            raise RuntimeError("ledger read failed")  # the transient failure unattended operation must survive
        return await original(run)

    monkeypatch.setattr(rt, "resume_pending", flaky)
    await rt.start()
    await _start_run(rt)
    rt._pause_at("gpt", time.time() + 0.4, "usage_limit", 0, "r1")
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    await rt.idle()
    assert stub.seen == [] and failures["n"] == 0  # held by the pause, whose timer has not fired yet
    for _ in range(80):
        await asyncio.sleep(0.05)
        if stub.seen:
            break
    await rt.stop()
    assert stub.seen == ["pln:develop"] and failures["n"] == 1  # re-armed with a timer, retried, delivered
    assert any("re-dispatch after the gpt pause failed" in e for e in rt.errors) and rt.health()["pauses"] == []


async def test_an_expired_pause_without_a_timer_does_not_hold_messages(repo):
    rt, messenger, _, _ = two_providers(repo)
    stub = Stub()
    rt.handlers["pln"] = stub
    rt._pauses["gpt"] = ProviderPause(provider="gpt", kind="usage_limit", until=time.time() - 1)
    await _start_run(rt)
    plan = await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    await rt._process((await _history(messenger, "r1"))[plan.id])
    assert stub.seen == ["pln:develop"] and rt._pauses == {}  # dropped on sight, never a permanent hold


async def test_auto_resume_is_for_local_histories_and_serving_processes_only(repo):
    class GuildScan(ColdCacheMessenger):  # Discord-like: loading a run's history scans the whole server
        local_history = False

    messenger = GuildScan()
    messenger.deliver = False
    rt, _, _, _ = two_providers(repo, messenger=messenger)
    await _start_run(rt)
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    rt2, _, _, _ = two_providers(repo, messenger=messenger)
    stub2 = Stub()
    rt2.handlers["pln"] = stub2
    await rt2.start()  # workflow.auto_resume is true, but the history is remote: nothing is loaded
    await rt2.idle()
    assert messenger.loaded == [] and stub2.seen == []
    await rt2.stop()
    rt3, _, _, _ = two_providers(repo, messenger=messenger)
    stub3 = Stub()
    rt3.handlers["pln"] = stub3
    await rt3.start(auto_resume=True)  # asked for explicitly
    await rt3.idle()
    assert "r1" in messenger.loaded and stub3.seen == ["pln:develop"]
    await rt3.stop()

    local = InMemoryMessenger()  # a local history, but a one-shot command (adw run, adw resume <run>)
    local.deliver = False
    rt4, _, _, _ = two_providers(repo, messenger=local)
    await _start_run(rt4)
    await rt4.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    rt5, _, _, _ = two_providers(repo, messenger=local)
    stub5 = Stub()
    rt5.handlers["pln"] = stub5
    await rt5.start(auto_resume=False)
    await rt5.idle()
    assert stub5.seen == []  # other runs are left alone
    await rt5.stop()

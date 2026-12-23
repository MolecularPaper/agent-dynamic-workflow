"""Unattended operation: a restarted process picks a run up from the file ledger (and from the mirror on a
fresh clone), a limited provider holds only its own agents, and a failing provider recovers by itself."""

from __future__ import annotations

import asyncio
import time

from src.domain.envelope import MsgType
from src.domain.work import RunView
from src.gitops.service import GitService
from src.llm.base import TransientLLMError, UsageLimitError
from src.llm.fake_provider import FakeProvider
from src.messaging.file_transport import FileMessenger
from src.orchestration.mirror import LedgerMirror
from tests.conftest import RUN_TIMEOUT, build_runtime, sh
from tests.integration.scenario import Scenario
from tests.unit.test_runtime_pauses import two_provider_catalog


async def _crash_after_first_task(rt, messenger) -> str:
    messenger.pause_after = lambda env: env.type == MsgType.TASK
    await rt.start()
    run = await rt.start_run("main", "Build a calculator")
    for _ in range(200):
        await rt.idle()
        if not messenger.deliver:
            break
    await rt.idle()
    await rt.stop()
    await messenger.close()
    return run


async def test_a_restarted_process_resumes_from_the_file_ledger_without_a_manual_resume(repo, tmp_path):
    scenario = Scenario(director_feedback_on_w1=False)
    ledger = tmp_path / "ledger"
    rt, messenger, _, _ = build_runtime(repo, scenario, messenger=FileMessenger(ledger))
    run = await _crash_after_first_task(rt, messenger)
    assert RunView(await FileMessenger(ledger).history(run)).unacked_actionable(), "the crash left pending messages"

    rt2, messenger2, _, pr2 = build_runtime(repo, scenario, messenger=FileMessenger(ledger))
    await rt2.start()  # auto-resume: nobody calls resume
    await rt2.wait_finished(run, timeout=RUN_TIMEOUT)
    await rt2.idle()
    await rt2.stop()
    await messenger2.close()
    assert rt2.errors == [] and pr2.calls
    view = RunView(await FileMessenger(ledger).history(run))
    assert view.finished and not view.unacked_actionable()
    assert await FileMessenger(ledger).list_runs() == [run]
    rt3, messenger3, _, pr3 = build_runtime(repo, scenario, messenger=FileMessenger(ledger))
    await rt3.start()  # a third start finds nothing to do: the run is finished
    await rt3.idle()
    await rt3.stop()
    assert pr3.calls == [] and rt3.errors == []


async def test_the_mirror_restores_a_run_on_a_fresh_clone(repo, tmp_path):
    scenario = Scenario(director_feedback_on_w1=False)
    ledger = tmp_path / "ledger"
    rt, messenger, _, _ = build_runtime(repo, scenario, messenger=FileMessenger(ledger))
    rt.mirror = LedgerMirror(rt.git, ledger, remote="origin", branch="adw/ledger", interval=1000, push_branches=True,
                             errors=rt.errors)
    run = await _crash_after_first_task(rt, messenger)  # stop() ran the final sync
    remote = repo.parent / "remote.git"
    assert sh("git", "ls-tree", "--name-only", "adw/ledger", cwd=remote) == f"{run}.jsonl"
    assert sh("git", "rev-parse", "--verify", f"adw/{run}/_base", cwd=remote)

    # the machine is replaced: a fresh clone, an empty ledger directory, no worktrees
    clone = tmp_path / "clone"
    sh("git", "clone", "-q", str(remote), str(clone), cwd=tmp_path)
    ledger2 = tmp_path / "ledger2"
    git2 = GitService(clone, tmp_path / "worktrees2")
    rt2, messenger2, _, pr2 = build_runtime(clone, scenario, messenger=FileMessenger(ledger2), git=git2)
    rt2.mirror = LedgerMirror(git2, ledger2, remote="origin", branch="adw/ledger", interval=1000, push_branches=True,
                              errors=rt2.errors)
    await rt2.start()  # restore, then auto-resume
    await rt2.wait_finished(run, timeout=RUN_TIMEOUT)
    await rt2.idle()
    await rt2.stop()
    await messenger2.close()
    assert rt2.errors == [] and pr2.calls
    assert RunView(await FileMessenger(ledger2).history(run)).finished
    mirrored = sh("git", "show", f"adw/ledger:{run}.jsonl", cwd=remote)
    assert mirrored == (ledger2 / f"{run}.jsonl").read_text(encoding="utf-8").rstrip("\n")  # the final sync


async def test_a_limited_provider_does_not_stop_the_others(repo):
    class Parallel(Scenario):
        def director_dispatch(self, req, step, agent, wi, n):
            return self.submit(work_orders=[
                {"id": "W1", "division": "engineering", "objective": "Implement calc.py", "depends_on": []},
                {"id": "W2", "division": "governance", "objective": "Document the calculator", "depends_on": []},
            ])

    scenario = Parallel(director_feedback_on_w1=False)
    state = {"limited": False, "gpt_during_pause": 0}

    def management(request, step):  # the fake provider: Director, HR, Divisions, Managers
        if request.metadata["turn"] == "manager_review_plan" and request.metadata["agent"] == "mgr:develop" \
                and not state["limited"]:
            state["limited"] = True
            # Long enough for a turn of the other provider to fall inside the pause on a loaded machine too: with
            # 0.6 s the third test run's host, building next to the tests, sometimes saw none.
            raise UsageLimitError("Claude usage limit reached", time.time() + 5.0)
        return scenario(request, step)

    class SlowTeam(FakeProvider):  # the gpt provider: Planners, Leaders, Workers
        async def complete(self, request):
            if request.metadata["agent"] == "pln:document":
                await asyncio.sleep(0.3)  # still working when fake hits its limit
            if "fake" in rt._pauses:
                state["gpt_during_pause"] += 1
            return await super().complete(request)

    rt, messenger, _, pr = build_runtime(repo, management, extra_providers={"gpt": SlowTeam(scenario, "gpt")},
                                         catalog=two_provider_catalog())
    rt.limit_resume_margin = 0.0
    await rt.start()
    run = await rt.start_run("main", "Build a calculator")
    await rt.wait_finished(run, timeout=RUN_TIMEOUT)  # nobody resumes: the fake pause ends by itself
    await rt.idle()
    await rt.stop()
    view = RunView(await messenger.history(run))
    assert view.finished and pr.calls and rt.errors == []
    limits = [e for e in view.of_type(MsgType.STATUS) if e.payload.get("kind") == "usage_limit"]
    assert [e.payload["provider"] for e in limits] == ["fake"]
    assert state["gpt_during_pause"] >= 1  # gpt agents kept working while fake waited for its reset
    assert rt.health()["pauses"] == []


async def test_a_provider_that_keeps_failing_recovers_without_a_manual_resume(repo):
    scenario = Scenario(director_feedback_on_w1=False)
    calls = {"n": 0}

    def responder(request, step):
        if request.metadata["turn"] == "division_dispatch" and calls["n"] < 5:
            calls["n"] += 1
            raise TransientLLMError("429 rate limited")
        return scenario(request, step)

    rt, messenger, _, pr = build_runtime(repo, responder, retry_backoff=[0.001])  # retry_delays=(0,): 2 attempts per turn
    await rt.start()
    run = await rt.start_run("main", "Build a calculator")
    await rt.wait_finished(run, timeout=RUN_TIMEOUT)
    await rt.idle()
    await rt.stop()
    view = RunView(await messenger.history(run))
    assert view.finished and len(pr.calls) == 1
    assert len(rt.errors) == 2 and all("kept failing" in e for e in rt.errors)  # each exhausted retry is recorded
    errors = view.of_type(MsgType.ERROR)
    assert len(errors) == 2 and all(e.payload["retryable"] and "자동으로 다시 시도합니다" in e.summary for e in errors)
    retries = [e for e in view.of_type(MsgType.STATUS) if e.payload.get("kind") == "retry"]
    assert [(e.payload["provider"], e.payload["attempt"]) for e in retries] == [("fake", 1), ("fake", 2)]

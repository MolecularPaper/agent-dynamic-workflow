from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from src.config import AdwConfig
from src.domain.envelope import MsgType, Verdict
from src.domain.org import REGISTRY_PATH
from src.domain.work import RunView
from src.gitops.service import GitService
from src.i18n import t
from src.messaging.memory_transport import InMemoryMessenger
from tests.conftest import RUN_TIMEOUT, ColdCacheMessenger, build_runtime, sh
from tests.integration.scenario import CALC_RESOLVED, Scenario


def _reviews(view: RunView, work_item: str, verdict: Verdict) -> int:
    return sum(1 for e in view.for_item(work_item) if e.type == MsgType.REVIEW and e.verdict == verdict)


async def run_to_completion(rt, messenger, run_id: str | None = None, instruction: str = "Build a calculator"):
    await rt.start()
    run = run_id or await rt.start_run("main", instruction)
    await rt.wait_finished(run, timeout=RUN_TIMEOUT)
    await rt.idle()
    return run


async def test_full_workflow(repo):
    scenario = Scenario()
    rt, messenger, provider, pr = build_runtime(repo, scenario)
    run = await run_to_completion(rt, messenger)
    view = RunView(await messenger.history(run))
    await rt.stop()

    assert rt.errors == []
    report = view.last(MsgType.FINAL_REPORT)
    assert report is not None and report.payload["pr_url"] == "https://github.com/example/demo/pull/1"
    assert pr.calls[0]["head"] == f"adw/{run}/_base" and pr.calls[0]["base"] == "main"

    base = f"adw/{run}/_base"
    files = sh("git", "ls-tree", "-r", "--name-only", base, cwd=repo).splitlines()
    for expected in ("calc.py", "tests/test_calc.py", "docs/calc.md", ".adw/org/ORG_CHART.md", REGISTRY_PATH):
        assert expected in files
    calc = sh("git", "show", f"{base}:calc.py", cwd=repo)
    assert '"""Add."""' in calc and "def sub" in calc  # director feedback applied on top of the resolved conflict
    assert "<<<<<<<" not in calc

    # the organization change went through HR → Director (FEEDBACK, then APPROVE) and was committed
    registry = yaml.safe_load(sh("git", "show", f"{base}:{REGISTRY_PATH}", cwd=repo))
    assert "security" in [d["id"] for d in registry["departments"]]
    org_reviews = [e.verdict for e in view.of_type(MsgType.REVIEW) if e.payload.get("scope") == "org"]
    assert org_reviews == [Verdict.FEEDBACK, Verdict.APPROVE]

    # only workers wrote files
    assert rt.audit.entries and all(agent.startswith("wkr:") for agent, _, _ in rt.audit.entries)

    # branch hierarchy: worker → team → department → run branch (merge notices in order per department)
    merges = [(e.work_item, e.payload["source"], e.payload["target"]) for e in view.of_type(MsgType.MERGE_NOTICE)]
    dev = [m for m in merges if m[0].startswith("W1/develop")]
    assert dev[0][2].endswith("/develop-core/_team")
    assert any(m[2] == f"adw/{run}/develop.w1/_dept" for m in dev)
    assert any(m[2] == base for m in dev)
    first_dept_merge = next(i for i, m in enumerate(dev) if m[2] == base)
    assert all(m[2] != base for m in dev[:first_dept_merge])

    # REJECT and conflict resolution happened for bob, FEEDBACK for alice
    assert _reviews(view, "W1/develop/develop-core/K2", Verdict.REJECT) == 1
    conflict_tasks = [e for e in view.of_type(MsgType.TASK) if e.payload.get("kind") == "conflict"]
    assert conflict_tasks and conflict_tasks[0].work_item == "W1/develop/develop-core/K2"
    assert _reviews(view, "W1/develop/develop-core/K1", Verdict.FEEDBACK) == 1

    # QA started only after develop was merged into the run branch
    qa_order = next(i for i, e in enumerate(view.envelopes) if e.type == MsgType.WORK_ORDER and e.work_item == "W1/qa")
    dev_merge = next(i for i, e in enumerate(view.envelopes)
                     if e.type == MsgType.MERGE_NOTICE and e.work_item == "W1/develop" and e.payload["target"] == base)
    assert dev_merge < qa_order

    # every protocol message went through the messenger and is acked when actionable
    assert len(messenger.posts) == len(view.envelopes)
    assert not view.unacked_actionable()
    assert view.total_usage().usd > 0

    # worker worktrees were removed at the end of the run; branches are kept by default
    assert f"adw/{run}/" not in sh("git", "worktree", "list", "--porcelain", cwd=repo)
    assert "adw__" not in " ".join(p.name for p in (repo.parent / "worktrees").glob("*"))
    assert len(sh("git", "for-each-ref", "--format=%(refname)", f"refs/heads/adw/{run}/", cwd=repo).split()) > 1

    # the run branch was pushed to the remote
    assert sh("git", "ls-remote", "origin", base, cwd=repo)
    assert calc.strip().startswith("def add") and CALC_RESOLVED.split("\n")[-2] in calc


async def test_resume_from_messenger_history(repo):
    scenario = Scenario(director_feedback_on_w1=False)
    rt, messenger, provider, pr = build_runtime(repo, scenario)
    # simulated crash: stop delivering right after the first worker task is posted
    messenger.pause_after = lambda env: env.type == MsgType.TASK
    await rt.start()
    run = await rt.start_run("main", "Build a calculator")
    for _ in range(200):
        await rt.idle()
        if not messenger.deliver:
            break
    await rt.idle()
    await rt.stop()
    pending = RunView(await messenger.history(run)).unacked_actionable()
    assert pending, "crash left unprocessed messages"

    # a brand-new runtime rebuilds everything from the messenger history and git
    rt2, _, _, pr2 = build_runtime(repo, scenario, messenger=messenger)
    await rt2.start()
    resumed = await rt2.resume(run)
    assert resumed >= 1
    await rt2.wait_finished(run, timeout=RUN_TIMEOUT)
    await rt2.idle()
    await rt2.stop()
    assert rt2.errors == []
    assert pr2.calls


class _CheckoutProbe(GitService):
    """Records the project's own ``git status`` after each checkout, and what the checkout of a branch still
    held after each reset of that branch."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.project_status: list[str] = []
        self.after_reset: list[tuple[Path, list[str]]] = []

    async def ensure_worktree(self, branch: str) -> Path:
        path = await super().ensure_worktree(branch)
        self.project_status.append(sh("git", "status", "--porcelain", cwd=self.repo))
        return path

    async def reset_branch(self, branch: str, to: str) -> None:
        await super().reset_branch(branch, to)
        checkout = await self.worktree_of(branch)
        if checkout is not None:
            self.after_reset.append((checkout, await self.changed_files(checkout)))


async def test_a_run_under_the_default_worktree_root_leaves_the_project_clean(repo):
    """The default root is ``.adw/worktree`` inside the project: the checkouts of the Workers never show in the
    project's own ``git status``, and nothing but the root's ignore file is left when the run ends."""
    root = AdwConfig().worktree_root(repo)
    assert root == repo / ".adw" / "worktree"
    git = _CheckoutProbe(repo, root)
    rt, messenger, _, pr = build_runtime(repo, Scenario(), git=git)
    run = await run_to_completion(rt, messenger)
    view = RunView(await messenger.history(run))
    await rt.stop()
    assert rt.errors == [] and view.last(MsgType.FINAL_REPORT) is not None and pr.calls
    assert _reviews(view, "W1/develop/develop-core/K2", Verdict.REJECT) == 1
    assert git.project_status and set(git.project_status) == {""}
    assert git.after_reset and all(root in checkout.parents and changed == [] for checkout, changed in git.after_reset)
    assert sorted(p.name for p in root.iterdir()) == [".gitignore"]
    assert sh("git", "status", "--porcelain", cwd=repo) == ""
    assert f"adw/{run}/" not in sh("git", "worktree", "list", "--porcelain", cwd=repo)


async def test_a_run_resumed_after_the_worktree_root_changed_keeps_the_checkouts_it_has(repo, tmp_path):
    """A run that began before the worktree root changed has the checkouts of its Worker branches under the
    earlier root. They are used, reset on a REJECT and removed where they are; new ones go under the new root."""
    scenario = Scenario(director_feedback_on_w1=False)
    earlier = tmp_path / "home" / "worktrees" / "project"
    rt, messenger, _, _ = build_runtime(repo, scenario, git=GitService(repo, earlier))
    messenger.pause_after = lambda env: env.type == MsgType.TASK  # simulated crash once the first task is posted
    await rt.start()
    run = await rt.start_run("main", "Build a calculator")
    for _ in range(200):
        await rt.idle()
        if not messenger.deliver:
            break
    await rt.idle()
    await rt.stop()
    assert any(earlier.iterdir()), "no checkout was made before the crash"

    root = AdwConfig().worktree_root(repo)
    git = _CheckoutProbe(repo, root)
    rt2, _, _, pr2 = build_runtime(repo, scenario, messenger=messenger, git=git)
    await rt2.start()
    assert await rt2.resume(run) >= 1
    await rt2.wait_finished(run, timeout=RUN_TIMEOUT)
    await rt2.idle()
    await rt2.stop()
    view = RunView(await messenger.history(run))
    assert rt2.errors == [] and pr2.calls
    assert _reviews(view, "W1/develop/develop-core/K2", Verdict.REJECT) == 1
    # the REJECT reset a checkout under the earlier root, and no reset left anything of the rejected attempt
    assert any(earlier in checkout.parents for checkout, _ in git.after_reset)
    assert all(changed == [] for _, changed in git.after_reset)
    assert not any(earlier.iterdir()) and sorted(p.name for p in root.iterdir()) == [".gitignore"]
    assert set(git.project_status) == {""} and sh("git", "status", "--porcelain", cwd=repo) == ""
    calc = sh("git", "show", f"adw/{run}/_base:calc.py", cwd=repo)
    assert "<<<<<<<" not in calc and "def add" in calc and "def sub" in calc


async def test_budget_pause_and_resume(repo):
    scenario = Scenario(director_feedback_on_w1=False)
    rt, messenger, provider, pr = build_runtime(repo, scenario, budget=0.001)
    await rt.start()
    run = await rt.start_run("main", "Build a calculator")
    for _ in range(100):
        await rt.idle()
        view = RunView(await messenger.history(run))
        if any(q.payload.get("kind") == "budget" for q in view.of_type(MsgType.QUESTION)):
            break
    view = RunView(await messenger.history(run))
    question = next(q for q in view.of_type(MsgType.QUESTION) if q.payload.get("kind") == "budget")
    assert not view.finished
    await rt.answer(run, "continue", budget_usd=1000)
    await rt.wait_finished(run, timeout=RUN_TIMEOUT)
    await rt.idle()
    await rt.stop()
    assert rt.errors == []
    assert question.to == "user"


async def test_concurrent_handlers_share_one_run_context(repo):
    rt, messenger, provider, pr = build_runtime(repo, Scenario())
    run = await rt.start_run("main", "Build a calculator")  # posts the DIRECTIVE only (runtime not started)
    built = []
    original = rt._build_context

    async def counting(run_id):
        built.append(run_id)
        return await original(run_id)

    rt._build_context = counting
    contexts = await asyncio.gather(*(rt.context(run) for _ in range(5)))
    assert len(built) == 1 and all(c is contexts[0] for c in contexts)


async def test_failed_turn_spend_is_recorded_on_the_error(repo):
    rt, messenger, provider, pr = build_runtime(repo, lambda req, step: "I will not call submit")
    await rt.start()
    run = await rt.start_run("main", "Build a calculator")
    await rt.idle()
    await rt.stop()
    view = RunView(await messenger.history(run))
    errors = view.of_type(MsgType.ERROR)
    # every attempt at the message is charged: the default three attempts, the last of which gives up
    assert len(errors) == rt.cfg.workflow.max_handler_attempts == 3
    assert all(e.usage is not None and e.usage.input_tokens > 0 and e.usage.usd > 0 for e in errors)
    assert view.total_usage().usd == pytest.approx(sum(e.usage.usd for e in errors))
    assert [e.payload.get("dead_letter", False) for e in errors] == [False, False, True]


async def test_department_merge_race_sends_the_leader_down_the_sync_path(repo):
    from src.domain.envelope import Envelope
    from src.gitops.service import MergeResult

    approve = [("submit", {"verdict": "APPROVE", "comments": "ok"})]
    rt, messenger, provider, pr = build_runtime(repo, lambda req, step: approve)
    run = await rt.start_run("main", "Build a calculator")
    await rt.context(run)

    async def can_merge(target, source):
        return MergeResult(merged=True)

    async def merge(target, source, message):  # another team merged first
        return MergeResult(merged=False, conflicts=["calc.py"])

    rt.git.can_merge, rt.git.merge = can_merge, merge
    submission = Envelope(run=run, type=MsgType.SUBMISSION, sender="ldr:develop/core", to="mgr:develop",
                          work_item="W1/develop/core")
    await rt.handlers["mgr"].on_team_submission(submission)
    view = RunView(await messenger.history(run))
    review = view.last(MsgType.REVIEW, work_item="W1/develop/core")
    assert review.payload["verdict"] == Verdict.FEEDBACK.value
    assert review.payload["conflict"]["files"] == ["calc.py"] and review.payload["conflict"]["sync_ref"].endswith("/_dept")


async def test_cleanup_deletes_intermediate_branches_unless_kept(repo):
    rt, messenger, provider, pr = build_runtime(repo, Scenario())
    rt.cfg.git.keep_branches = False
    run = await rt.start_run("main", "Build a calculator")
    ctx = await rt.context(run)
    worker = f"adw/{run}/develop.w1/core/_team"
    unmerged = f"adw/{run}/develop.w1/core/bob.k2"
    await rt.git.create_branch(worker, ctx.work_branch)
    await rt.git.create_branch(unmerged, ctx.work_branch)
    await rt.git.ensure_worktree(worker)
    wt = await rt.git.ensure_worktree(unmerged)
    (wt / "wip.py").write_text("x = 1\n")
    await rt.git.commit_all(wt, "work in progress", "wkr:develop/core/bob")
    await rt.cleanup_run(ctx)
    remaining = sh("git", "for-each-ref", "--format=%(refname:short)", f"refs/heads/adw/{run}/", cwd=repo).split()
    assert sorted(remaining) == sorted([ctx.work_branch, unmerged])  # unmerged commits are never deleted
    worktrees = sh("git", "worktree", "list", "--porcelain", cwd=repo)
    assert worker not in worktrees and unmerged not in worktrees


async def test_slash_commands_load_history_after_a_restart(repo):
    messenger = ColdCacheMessenger()
    rt, _, provider, pr = build_runtime(repo, Scenario(), messenger=messenger)
    run = await rt.start_run("main", "Build a calculator")
    await rt.send(run, MsgType.QUESTION, "director", "user", summary="Budget reached", payload={"kind": "budget"})
    assert await rt.answer(None, "go on", budget_usd=5) == t("commands.answer_recorded", run=run)
    progress, document = await rt.status(run)
    assert progress.startswith(f"## {t('run.progress.title')} 0% · ") and "Build a calculator" in document
    view = RunView(await messenger.history(run))
    assert view.approved_budget_increase() == 5


async def test_cancelling_a_run_removes_its_worktrees(repo):
    rt, messenger, provider, pr = build_runtime(repo, Scenario())
    run = await rt.start_run("main", "Build a calculator")
    ctx = await rt.context(run)
    worker = f"adw/{run}/develop.w1/core/alice.k1"
    await rt.git.create_branch(worker, ctx.work_branch)
    await rt.git.ensure_worktree(worker)
    await rt.cancel(run)
    await rt.start()
    await rt.idle()
    await rt.stop()
    assert worker not in sh("git", "worktree", "list", "--porcelain", cwd=repo)


async def test_worktrees_created_while_a_cancel_arrives_are_released(repo):
    rt, messenger, provider, pr = build_runtime(repo, Scenario())
    run = await rt.start_run("main", "Build a calculator")
    ctx = await rt.context(run)
    worker = f"adw/{run}/develop.w1/core/alice.k1"

    class SlowWorker:  # a turn that was already running when the user cancelled
        async def handle(self, env):
            await rt.cancel(run)
            await rt.git.create_branch(worker, ctx.work_branch)
            await rt.git.ensure_worktree(worker)

    rt.handlers["wkr"] = SlowWorker()
    task = await rt.send(run, MsgType.TASK, "ldr:develop/core", "wkr:develop/core/alice", work_item="W1/x/K1")
    stored = next(m for m in await messenger.history(run) if m.envelope.id == task.id)
    await rt._process(stored)
    assert worker not in sh("git", "worktree", "list", "--porcelain", cwd=repo)


async def test_runless_answer_only_fetches_the_newest_run(repo):
    messenger = ColdCacheMessenger()
    rt, _, provider, pr = build_runtime(repo, Scenario(), messenger=messenger)
    for run in ("r1", "r2", "r3"):
        await rt.send(run, MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x"})
    assert await rt.answer(None, "hello") == t("commands.no_open_question_latest", run="r3")
    assert messenger.loaded == ["r3"]


async def test_messages_of_a_run_started_before_this_process_load_its_history_once(repo):
    messenger = ColdCacheMessenger()
    rt, _, provider, pr = build_runtime(repo, Scenario(), messenger=messenger)
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    task = await rt.send("r1", MsgType.TASK, "ldr:develop/core", "wkr:develop/core/alice", work_item="W1/x/K1")
    seen = []

    class Probe:
        async def handle(self, env):
            seen.append((await rt.view(env.run)).directive is not None)

    rt.handlers["wkr"] = Probe()
    stored = next(m for m in await InMemoryMessenger.history(messenger, "r1") if m.envelope.id == task.id)
    await asyncio.gather(rt._process(stored), rt._ensure_loaded("r1"), rt._ensure_loaded("r1"))
    assert seen == [True] and messenger.loaded == ["r1"]  # handled with full history, fetched once
    rt.handlers["director"] = Probe()  # keep the re-dispatched DIRECTIVE from starting a real run
    assert await rt.resume_command("r1") == t("commands.resumed", count=1, run="r1")
    await rt.idle()
    await rt.stop()


async def test_the_dashboard_reports_a_finished_run(repo):
    import httpx

    from src.dashboard.server import DashboardServer

    rt, messenger, _, _ = build_runtime(repo, Scenario())
    server = DashboardServer(rt, port=0, live=True)
    async with httpx.AsyncClient(base_url=await server.start()) as client:
        run = await run_to_completion(rt, messenger)
        overview = (await client.get("/api/overview")).json()
        assert overview["health"]["live"] is True and overview["health"]["errors"] == []
        (row,) = overview["runs"]
        assert row["run"] == run and row["state"] == "finished" and row["cost_usd"] > 0
        assert row["pr_url"] == "https://github.com/example/demo/pull/1"
        assert row["work_items"]["approved"] == row["work_items"]["total"] > 0

        detail = (await client.get(f"/api/runs/{run}")).json()
        assert len(detail["messages"]) == min(200, len(await messenger.history(run)))
        assert all(w["approved"] for w in detail["work_item_rows"])
        assert {u["agent"] for u in detail["usage_by_agent"]} >= {"director", "hr"}
        assert detail["final_report"]["pr_url"] == row["pr_url"]
        assert detail["org_summary"] and "security" in detail["org_summary"]  # the run's own registry
        assert detail["branches"] and not any(b["worktree"] for b in detail["branches"])  # released at the end

        res = await client.post(f"/api/runs/{run}/resume", json={})
        assert res.status_code == 200 and res.json()["result"] == t(
            "commands.resumed_but", count=0, run=run, reason=t("commands.wait.finished"))
    await server.stop()
    await rt.stop()


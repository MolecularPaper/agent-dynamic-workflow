"""Regressions of the adversarial bug audit (stage 2): run ids, review idempotency, review-round counting,
transient failures, cancellation, merges under project hooks, run listing and answer validation."""

from __future__ import annotations

import asyncio
import stat
from types import SimpleNamespace

import pytest

from src.agents.schemas import FinalReport
from src.config import DiscordConfig
from src.domain.envelope import Envelope, MsgType, Verdict, is_run_id
from src.domain.work import RunView
from src.gitops.service import GitError, GitService
from src.i18n import t
from src.llm.base import TransientLLMError
from tests.conftest import RUN_TIMEOUT, build_runtime, sh
from tests.integration.scenario import Scenario


async def test_runs_started_in_the_same_second_get_distinct_ids(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    await messenger.observe()
    ids = [await rt.start_run("main", "x") for _ in range(3)]
    assert len(set(ids)) == 3 and all(is_run_id(i) for i in ids)
    for run in ids:
        assert len(RunView(await messenger.history(run)).of_type(MsgType.DIRECTIVE)) == 1
    assert is_run_id("r20260901-000000") and not is_run_id("Question about ADW") and not is_run_id("r1")


async def test_a_submission_already_reviewed_is_not_decided_again(repo):
    """A budget or usage-limit pause inside finalize re-runs the SUBMISSION handler: the review turn (the most
    expensive one, and a second verdict could contradict the first) must not run again."""
    turns: list[str] = []

    def responder(request, step):
        turns.append(request.metadata["turn"])
        assert request.metadata["turn"] != "director_review", "the review turn ran a second time"
        return [("submit", {"title": "t", "summary": "s", "details": "d", "risks": []})]

    rt, messenger, provider, _ = build_runtime(repo, responder)
    await messenger.observe()
    run = await rt.start_run("main", "x")
    ctx = await rt.context(run)
    submission = Envelope(run=run, type=MsgType.SUBMISSION, sender="div:engineering", to="director", work_item="W1",
                          summary="done", payload={"merges": []})
    await messenger.post(submission)
    await messenger.post(Envelope(run=run, type=MsgType.REVIEW, sender="director", to="div:engineering", work_item="W1",
                                  reply_to=submission.id, summary="ok", payload={"verdict": "APPROVE", "comments": "ok"}))
    await rt.handlers["director"].on_submission(submission)
    reviews = [e for e in RunView(await messenger.history(run)).of_type(MsgType.REVIEW) if e.sender == "director"]
    assert len(reviews) == 1 and "director_review" not in turns
    assert ctx.run == run


def test_review_rounds_ignore_conflict_notices_and_other_proposals():
    run = "r20260930-000000-abcd"
    wi = "W1/develop/core"
    proposals = {w: Envelope(run=run, type=MsgType.WORKER_PROPOSAL, sender="ldr:develop/core", to="mgr:develop",
                             work_item=wi, summary=w, payload={"worker": w}) for w in ("w1", "w2")}
    reviews = [Envelope(run=run, type=MsgType.REVIEW, sender="mgr:develop", to="ldr:develop/core", work_item=wi,
                        reply_to=proposals[w].id, summary="fix", payload={"verdict": "FEEDBACK", "scope": "proposal"})
               for w in ("w1", "w1", "w2")]
    conflicts = [Envelope(run=run, type=MsgType.REVIEW, sender="mgr:develop", to="ldr:develop/core", work_item=wi,
                          summary="sync", payload={"verdict": "FEEDBACK", "comments": "merge conflict",
                                                   "conflict": {"sync_ref": "x", "files": ["a"]}}) for _ in range(3)]
    real = Envelope(run=run, type=MsgType.REVIEW, sender="mgr:develop", to="ldr:develop/core", work_item=wi,
                    summary="tests missing", payload={"verdict": "FEEDBACK", "comments": "tests missing"})
    from src.domain.envelope import StoredMessage

    view = RunView([StoredMessage(envelope=e, acked=True, message_id=e.id) for e in [*proposals.values(), *reviews, *conflicts, real]])
    assert view.review_rounds(wi, "mgr:develop", "proposal", Verdict.FEEDBACK, subject="w1") == 2
    assert view.review_rounds(wi, "mgr:develop", "proposal", Verdict.FEEDBACK, subject="w2") == 1
    assert view.review_rounds(wi, "mgr:develop", "work", Verdict.FEEDBACK) == 1  # the conflict syncs do not count


async def test_a_turn_that_failed_on_transient_provider_errors_can_be_resumed(repo):
    """429/5xx beyond the retries used to end with ERROR + ack: nothing left to resume, the run dead for good."""
    scenario = Scenario(director_feedback_on_w1=False)
    calls = {"n": 0}

    def responder(request, step):
        if request.metadata["turn"] == "division_dispatch" and calls["n"] < 5:
            calls["n"] += 1
            raise TransientLLMError("429 rate limited")
        return scenario(request, step)

    rt, messenger, provider, pr = build_runtime(repo, responder)  # retry_delays=(0,): two attempts per turn
    await rt.start()
    run = await rt.start_run("main", "Build a calculator")
    await rt.idle()
    view = RunView(await messenger.history(run))
    error = view.of_type(MsgType.ERROR)[0]
    assert "kept failing" in error.payload["error"] and error.payload["retryable"] is True
    assert "모델 서비스가 응답하지 않습니다" in error.summary  # told in the operator's words
    assert [m.envelope.type for m in view.unacked_actionable()] == [MsgType.WORK_ORDER]  # left for resume
    calls["n"] = 5  # the provider recovered
    assert await rt.resume(run) >= 1
    await rt.wait_finished(run, timeout=RUN_TIMEOUT)
    await rt.idle()
    await rt.stop()
    assert RunView(await messenger.history(run)).finished and len(pr.calls) == 1


async def test_cancelling_a_run_during_a_worker_turn_posts_no_error(repo):
    scenario = Scenario(director_feedback_on_w1=False)
    rt, messenger, provider, pr = build_runtime(repo, scenario)
    gate = asyncio.Event()
    original = provider.complete

    async def slow(request):
        if request.metadata["turn"] == "worker_execute":
            gate.set()
            await asyncio.sleep(0.3)  # the user cancels meanwhile; the worktree is removed under the turn
        return await original(request)

    provider.complete = slow
    await rt.start()
    run = await rt.start_run("main", "Build a calculator")
    await asyncio.wait_for(gate.wait(), 30)
    await rt.cancel(run)
    await rt.idle()
    await asyncio.sleep(0.5)
    await rt.idle()
    await rt.stop()
    view = RunView(await messenger.history(run))
    assert view.cancelled and not view.finished and not view.unacked_actionable() and pr.calls == []
    assert f"adw/{run}/" not in sh("git", "worktree", "list", "--porcelain", cwd=repo)
    assert view.of_type(MsgType.ERROR) == [] and rt.errors == []


async def test_merges_in_a_worktree_skip_the_projects_hooks(tmp_path):
    """husky-style core.hooksPath with a failing pre-merge-commit hook: the runtime's own merges (like its
    commits, --no-verify) must not depend on the project's hook tool chain being installed in the worktree."""
    repo = tmp_path / "repo"
    repo.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=repo)
    sh("git", "config", "user.email", "t@example.com", cwd=repo)
    sh("git", "config", "user.name", "t", cwd=repo)
    hooks = repo / ".husky"
    hooks.mkdir()
    hook = hooks / "pre-merge-commit"
    hook.write_text("#!/bin/sh\necho 'lint-staged: node_modules missing' >&2\nexit 1\n")
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    (repo / "a.txt").write_text("a\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "init", cwd=repo)
    sh("git", "config", "core.hooksPath", ".husky", cwd=repo)
    sh("git", "branch", "adw/r1/develop.w1/_team", cwd=repo)
    sh("git", "branch", "adw/r1/develop.w1/core/alice.k1", cwd=repo)
    sh("git", "checkout", "-q", "adw/r1/develop.w1/_team", cwd=repo)
    (repo / "b.txt").write_text("b\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "team", cwd=repo)
    sh("git", "checkout", "-q", "main", cwd=repo)
    git = GitService(repo, tmp_path / "wt")
    wt = await git.ensure_worktree("adw/r1/develop.w1/core/alice.k1")
    (wt / "c.txt").write_text("c\n")
    assert await git.commit_all(wt, "worker change", "alice")
    assert await git.merge_into_worktree(wt, "adw/r1/develop.w1/_team", "alice") == []
    assert (wt / "b.txt").exists()


async def test_the_discord_run_list_contains_run_threads_only():
    from src.messaging.discord_transport import DiscordMessenger

    m = DiscordMessenger(DiscordConfig(guild_id=1), category="demo", register_commands=False)
    m._ready.set()

    class Forum:
        threads = [SimpleNamespace(name="r20260930-010000-1a2b"), SimpleNamespace(name="Question about ADW"),
                   SimpleNamespace(name="zzz")]

        async def archived_threads(self, limit=None):
            for thread in [SimpleNamespace(name="r20260901-000000 · W1/dev")]:
                yield thread

    m._guild = SimpleNamespace(id=1)
    m._channels["adw-runs"] = Forum()
    assert await m.list_runs() == ["r20260901-000000", "r20260930-010000-1a2b"]


async def test_budget_answers_must_be_positive_finite_amounts(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    await messenger.observe()
    run = await rt.start_run("main", "x")
    await messenger.post(Envelope(run=run, type=MsgType.QUESTION, sender="director", to="user", summary="?",
                                  payload={"kind": "budget"}))
    for bad in (-5.0, 0.0, float("inf"), float("nan")):
        with pytest.raises(ValueError, match="0보다 큰 금액"):
            await rt.answer(run, "ok", bad)
    assert RunView(await messenger.history(run)).of_type(MsgType.ANSWER) == []
    assert await rt.answer(run, "ok", 5.0) == t("commands.answer_recorded", run=run)


async def test_an_unknown_base_branch_is_explained_with_the_branch_the_repository_has(repo, tmp_path):
    """git answers `fatal: Needed a single revision` both for a repository without a commit and for a branch name
    it does not have. The operator is told which of the two it is and, for the latter, the branch checked out."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    await messenger.observe()
    sh("git", "branch", "-m", "main", "trunk", cwd=repo)
    with pytest.raises(GitError) as refused:
        await rt.start_run("main", "x")
    message = str(refused.value)
    assert message.startswith("기준 브랜치를 찾을 수 없습니다(main).") and "지금 사용 중인 브랜치는 trunk입니다." in message
    assert "rev-parse" not in message and "Needed a single revision" in refused.value.said  # git's words stay in `said`
    assert await messenger.list_runs() == []  # refused before the DIRECTIVE is posted
    assert await rt.start_run("trunk", "x")

    empty = tmp_path / "empty"
    empty.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=empty)
    rt, _, _, _ = build_runtime(empty, lambda *_: None)
    with pytest.raises(GitError, match="저장소에 커밋이 하나도 없어 run을 시작할 수 없습니다"):
        await rt.start_run("main", "x")


async def test_the_pr_base_must_be_a_branch_when_a_pr_is_opened(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    await messenger.observe()
    sh("git", "branch", "feature", cwd=repo)
    sh("git", "push", "-q", "origin", "feature", cwd=repo)
    sh("git", "branch", "-D", "feature", cwd=repo)  # remote-tracking only
    run = await rt.start_run("origin/feature", "x")
    payload = RunView(await messenger.history(run)).directive.payload
    assert payload["base_branch"] == "origin/feature" and payload["pr_base"] == "feature"
    # The run branch is created from the revision as given (a bare `feature` would not resolve here: there is
    # no local branch), and only the PR targets the branch name.
    ctx = await rt.context(run)
    assert ctx.pr_base == "feature" and ctx.base_branch == "origin/feature"
    base_head, work_head = await rt.git.rev("origin/feature"), await rt.git.rev(ctx.work_branch)
    assert await rt.git.is_ancestor(base_head, work_head)  # run branch = base + the registry commit
    pr = rt.pr_creator
    await rt.deliver(ctx, "t", "b")
    assert pr.calls[-1]["base"] == "feature"
    run = await rt.start_run("HEAD", "x")  # HEAD on the checked-out branch is that branch
    assert RunView(await messenger.history(run)).directive.payload["pr_base"] == "main"
    sh("git", "checkout", "-q", "--detach", cwd=repo)
    with pytest.raises(GitError, match="브랜치가 아닙니다"):
        await rt.start_run("HEAD", "x")
    rt.cfg.git.create_pr = False
    assert await rt.start_run("HEAD", "x")  # a local experiment without a PR may start on any revision


async def test_a_report_turn_reads_the_final_report_schema(repo):
    assert FinalReport(title="t", summary="s", details="d").risks == []

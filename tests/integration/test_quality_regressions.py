"""Regressions of the adversarial code-quality audit (stage 5): contracts that two functions must share
(``can_merge``/``merge``, the two executor loops), failure paths that used to be silent (usage-limit resume,
temp worktrees), and API answers that used to be 500s."""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path

import pytest

from src.domain.envelope import MsgType
from src.domain.seed import default_registry
from src.gitops.service import GitError, GitService
from src.llm.catalog import ModelInfo
from src.llm.router import ModelRouter
from tests.conftest import build_runtime, fake_catalog


async def test_can_merge_and_merge_give_the_same_answer_when_merge_tree_fails(repo):
    """A broken merge-tree used to make can_merge say "mergeable" while merge raised: the reviewer was
    consulted (an LLM turn) about a merge that then failed."""
    git = GitService(repo, repo.parent / "worktrees")
    await git.create_branch("adw/r1/_base", "main")
    await git.create_branch("adw/r1/d.w1/_dept", "adw/r1/_base")
    wt = await git.ensure_worktree("adw/r1/d.w1/_dept")
    (wt / "f.txt").write_text("x\n")
    await git.commit_all(wt, "x", "adw test")
    real_run = git.run

    async def broken_merge_tree(*args, **kwargs):
        if args and args[0] == "merge-tree":
            return 128, "", "fatal: bad object"
        return await real_run(*args, **kwargs)

    git.run = broken_merge_tree  # type: ignore[method-assign]
    with pytest.raises(GitError, match="merge-tree failed"):
        await git.can_merge("adw/r1/_base", "adw/r1/d.w1/_dept")
    with pytest.raises(GitError, match="merge-tree failed"):
        await git.merge("adw/r1/_base", "adw/r1/d.w1/_dept", "m")


def test_validate_hierarchy_reports_unassigned_and_unknown_models_instead_of_raising():
    cat = fake_catalog()
    router = ModelRouter(cat, {"fake"}, "claude-opus-5-5")
    org = default_registry()
    problems = router.validate_hierarchy(org)  # nothing assigned yet
    assert problems and all(p.endswith("has no model assigned") or "acts as division" in p for p in problems)
    router.assign(org)
    assert router.validate_hierarchy(org) == []
    org.departments[0].planner.model = "gone-model"  # removed from .adw/models.yaml after the assignment
    assert any("gone-model is not in the catalog" in p for p in router.validate_hierarchy(org))
    cat.add(ModelInfo(id="too-strong", provider="fake", performance_score=99))
    org.departments[0].planner.model = "too-strong"
    assert any("planner is not below management" in p for p in router.validate_hierarchy(org))


async def test_a_failed_re_dispatch_after_the_usage_limit_keeps_the_run_paused(repo):
    """The reset task clears the paused set before re-dispatching; a run whose re-dispatch fails must go back
    into it (visible in health()) and into ``errors`` instead of vanishing with an unobserved exception."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    await messenger.observe()
    resumed: list[str] = []

    async def resume_pending(run: str) -> int:
        if run == "r-bad":
            raise RuntimeError("messenger down")
        resumed.append(run)
        return 0

    rt.resume_pending = resume_pending  # type: ignore[method-assign]
    from src.orchestration.pauses import ProviderPause

    rt._pauses["fake"] = ProviderPause(provider="fake", kind="usage_limit", until=time.time(), runs={"r-bad", "r-good"})
    await rt._resume_provider("fake")
    assert resumed == ["r-good"]
    assert rt.health()["paused_runs"] == ["r-bad"] and rt.health()["pauses"][0]["provider"] == "fake"
    assert any("r-bad" in e and "messenger down" in e for e in rt.errors)


async def test_run_checks_leaves_no_temp_directory_when_the_worktree_cannot_be_added(repo):
    rt, _, _, _ = build_runtime(repo, lambda *_: None)
    rt.cfg.tools.allowed_commands = ["true"]
    before = {p for p in Path(tempfile.gettempdir()).glob("adw-checks-*")}
    with pytest.raises(GitError):
        await rt.run_checks("refs/heads/does-not-exist", ["true"])
    assert {p for p in Path(tempfile.gettempdir()).glob("adw-checks-*")} == before


async def test_the_dashboard_rejects_non_object_json_bodies_with_400(repo):
    from tests.unit.test_dashboard import _Server

    async with _Server(repo) as s:
        for body in ([1, 2], "x", 3):
            res = await s.client.post("/api/settings", json=body)
            assert res.status_code == 400 and "JSON 객체" in res.json()["error"], body
        res = await s.client.post("/api/settings", content="{not json", headers={"Content-Type": "application/json"})
        assert res.status_code == 400 and "JSON으로 읽을 수 없습니다" in res.json()["error"]


async def test_observe_only_messengers_do_not_process_messages(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    await messenger.observe()
    run = await rt.start_run("main", "x")
    await asyncio.sleep(0)
    history = await messenger.history(run)
    assert [m.envelope.type for m in history] == [MsgType.DIRECTIVE] and not history[0].acked

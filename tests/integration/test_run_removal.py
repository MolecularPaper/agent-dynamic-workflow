"""Deleting a run: what goes with it, what stays, and what a refused deletion leaves behind."""

from __future__ import annotations

import asyncio

import pytest

from src.domain.envelope import Envelope, MsgType, StoredMessage
from src.errors import RunDeletionRefused
from src.gitops.service import GitService
from src.messaging.file_transport import LEDGER_SUFFIX, FileMessenger
from src.orchestration.mirror import LedgerMirror
from tests.conftest import RUN_TIMEOUT, build_runtime, sh
from tests.integration.scenario import Scenario
from tests.integration.test_e2e_run import run_to_completion


def _never(*_):
    raise AssertionError("no model turn is expected")


def _branches(repo, run: str) -> list[str]:
    return sh("git", "for-each-ref", "--format=%(refname:short)", f"refs/heads/adw/{run}/", cwd=repo).splitlines()


async def _cancelled_run_with_a_worktree(rt) -> tuple[str, str]:
    """A cancelled run that still holds an unmerged worker branch in a worktree (the runtime is not started)."""
    run = await rt.start_run("main", "Build a calculator")
    ctx = await rt.context(run)
    worker = f"adw/{run}/develop.w1/core/alice.k1"
    await rt.git.create_branch(worker, ctx.work_branch)
    await rt.git.ensure_worktree(worker)
    await rt.cancel(run)
    return run, worker


async def test_deleting_a_finished_run_removes_its_branches_trace_and_history(repo, tmp_path):
    ledger, traces = tmp_path / "ledger", tmp_path / "trace"
    messenger = FileMessenger(ledger)
    rt, _, _, _ = build_runtime(repo, Scenario(), messenger=messenger, trace_dir=traces)
    run = await run_to_completion(rt, messenger)
    other = await rt.start_run("main", "Another run")  # the runtime is running, so this run is worked on as well
    await rt.wait_finished(other, timeout=RUN_TIMEOUT)
    await rt.idle()
    kept = _branches(repo, other)  # the other run is at rest: the deletion must leave all of it
    assert kept and (traces / other).is_dir()
    assert _branches(repo, run) and (traces / run).is_dir() and (ledger / f"{run}{LEDGER_SUFFIX}").is_file()

    await rt.delete_run(run)

    assert _branches(repo, run) == []
    assert not (traces / run).exists() and not (ledger / f"{run}{LEDGER_SUFFIX}").exists()
    assert await messenger.list_runs() == [other] and await messenger.history(run) == []
    assert run not in rt.health()["loaded_runs"] and rt.org_of(run) is None
    assert _branches(repo, other) == kept and (traces / other).is_dir()
    assert (ledger / f"{other}{LEDGER_SUFFIX}").is_file()
    assert sh("git", "status", "--porcelain", cwd=repo) == ""  # the project's own work tree is untouched
    await rt.stop()


async def test_deleting_a_cancelled_run_removes_its_worktrees_and_unmerged_branches(repo):
    rt, messenger, _, _ = build_runtime(repo, _never)
    run, worker = await _cancelled_run_with_a_worktree(rt)
    checkout = rt.git.worktree_path(worker)
    assert checkout.is_dir()

    await rt.delete_run(run)

    assert _branches(repo, run) == [] and not checkout.exists()
    assert worker not in sh("git", "worktree", "list", "--porcelain", cwd=repo)
    assert await messenger.history(run) == []


async def test_a_run_in_progress_is_not_deleted(repo):
    rt, messenger, _, _ = build_runtime(repo, _never)
    run = await rt.start_run("main", "Build a calculator")
    await rt.context(run)
    with pytest.raises(RunDeletionRefused, match="진행 중인 run은 삭제할 수 없습니다"):
        await rt.delete_run(run)
    assert _branches(repo, run) == [f"adw/{run}/_base"] and len(await messenger.history(run)) == 1


async def test_a_run_that_was_never_started_is_deleted(repo):
    rt, messenger, _, _ = build_runtime(repo, _never)
    await rt.send("r20261224-000000-abcd", MsgType.STATUS, "runtime", "log", summary="a post without a directive")
    await rt.delete_run("r20261224-000000-abcd")
    assert await messenger.list_runs() == []


async def test_a_branch_git_keeps_stops_the_deletion_and_leaves_the_run_listed(repo):
    rt, messenger, _, _ = build_runtime(repo, _never)
    run, worker = await _cancelled_run_with_a_worktree(rt)
    base = f"adw/{run}/_base"
    sh("git", "checkout", "-q", base, cwd=repo)  # git does not delete the branch that is checked out

    with pytest.raises(RunDeletionRefused) as refused:
        await rt.delete_run(run)

    assert base in str(refused.value) and worker not in str(refused.value)  # only the branch that is left is named
    assert str(refused.value).endswith("다시 삭제하세요.")
    assert _branches(repo, run) == [base]
    assert await messenger.list_runs() == [run]  # still listed: the deletion can be asked for again

    sh("git", "checkout", "-q", "main", cwd=repo)
    await rt.delete_run(run)
    assert _branches(repo, run) == [] and await messenger.list_runs() == []


async def test_a_run_whose_message_is_being_handled_is_not_deleted(repo):
    rt, messenger, _, _ = build_runtime(repo, _never)
    entered, release = asyncio.Event(), asyncio.Event()

    class Waiting:  # a Director turn that is still running when the operator cancels and deletes
        async def handle(self, env):
            entered.set()
            await release.wait()

    rt.handlers["director"] = Waiting()
    await rt.start()
    run = await rt.start_run("main", "Build a calculator")
    await asyncio.wait_for(entered.wait(), 5)
    await rt.cancel(run)
    with pytest.raises(RunDeletionRefused, match="메시지를 처리하는 중입니다"):
        await rt.delete_run(run)
    assert len(await messenger.history(run)) == 2

    release.set()
    await rt.idle()
    await rt.delete_run(run)
    assert await messenger.list_runs() == []
    await rt.stop()


async def test_a_message_of_a_deleted_run_starts_no_handler(repo):
    rt, messenger, _, _ = build_runtime(repo, _never)
    handled: list[str] = []

    class Recording:
        async def handle(self, env):
            handled.append(env.id)

    rt.handlers["hr"] = Recording()
    run, _ = await _cancelled_run_with_a_worktree(rt)
    await rt.start()  # the cancelled run's messages are acked without a turn
    await rt.idle()
    await rt.delete_run(run)

    late = StoredMessage(envelope=Envelope(run=run, type=MsgType.CANCEL, sender="user", to="hr"), message_id="9")
    await rt.on_message(late)  # a post that arrives after the deletion
    rt.redispatch(late, 0)  # the retry timer of a message that had failed before the deletion
    await rt.idle()
    assert handled == [] and "hr" not in [box["address"] for box in rt.health()["mailboxes"]]
    assert await messenger.list_runs() == [] and rt.errors == []
    await rt.stop()


async def test_the_mirror_forgets_the_branches_of_a_deleted_run_and_keeps_them_on_the_remote(repo, tmp_path):
    ledger = tmp_path / "ledger"
    messenger = FileMessenger(ledger)
    git = GitService(repo, repo.parent / "worktrees")
    mirror = LedgerMirror(git, ledger, remote="origin", branch="adw/ledger", interval=1000, push_branches=True,
                          errors=[])
    rt, _, _, _ = build_runtime(repo, _never, messenger=messenger, git=git, mirror=mirror)
    remote = repo.parent / "remote.git"
    run, worker = await _cancelled_run_with_a_worktree(rt)
    await mirror.start()
    await mirror.sync()
    pushed = sh("git", "for-each-ref", "--format=%(refname)", f"refs/adw-mirror/origin/adw/{run}/", cwd=repo)
    assert pushed.splitlines() and sh("git", "rev-parse", worker, cwd=remote)

    await rt.delete_run(run)
    await mirror.stop()  # the final sync

    assert sh("git", "for-each-ref", "--format=%(refname)", f"refs/adw-mirror/origin/adw/{run}/", cwd=repo) == ""
    assert sh("git", "rev-parse", worker, cwd=remote)  # the copy on the remote is not deleted
    assert f"{run}{LEDGER_SUFFIX}" not in sh("git", "ls-tree", "--name-only", "adw/ledger", cwd=remote)
    assert rt.errors == []

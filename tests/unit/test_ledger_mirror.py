"""The ledger mirror: the file ledger and the run branches survive on the remote and come back on a fresh clone."""

from __future__ import annotations

from pathlib import Path

from adw.gitops.service import GitService
from adw.orchestration.mirror import LedgerMirror
from tests.conftest import sh


def _mirror(git: GitService, ledger: Path, errors: list[str], remote: str = "origin") -> LedgerMirror:
    return LedgerMirror(git, ledger, remote=remote, branch="adw/ledger", interval=1000, push_branches=True,
                        errors=errors)


async def test_the_ledger_is_committed_to_its_branch_and_pushed_with_the_run_branches(repo, tmp_path):
    git = GitService(repo, repo.parent / "worktrees")
    remote = repo.parent / "remote.git"
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n', encoding="utf-8")
    (ledger / ".lock").write_text("")
    errors: list[str] = []
    mirror = _mirror(git, ledger, errors)
    await mirror.start()
    await mirror.sync()
    assert mirror.last_commit and mirror.last_error is None and errors == [] and mirror.last_sync_at
    assert sh("git", "ls-tree", "--name-only", "adw/ledger", cwd=remote) == "r1.jsonl"  # the lock file is not mirrored
    first = mirror.last_commit
    await mirror.sync()
    assert mirror.last_commit == first  # an unchanged ledger makes no commit

    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n{"k": "ack"}\n', encoding="utf-8")
    await git.create_branch("adw/r1/_base", "main")
    await mirror.sync()
    assert mirror.last_commit != first and sh("git", "rev-parse", "adw/ledger^", cwd=remote) == first  # parent chain
    assert sh("git", "rev-parse", "adw/r1/_base", cwd=remote) == sh("git", "rev-parse", "adw/r1/_base", cwd=repo)

    # a run branch reset to another commit (REJECT) is force-pushed; the project's work tree stays untouched
    sh("git", "checkout", "-q", "-b", "tmp", cwd=repo)
    (repo / "x.txt").write_text("x\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "x", cwd=repo)
    sh("git", "checkout", "-q", "main", cwd=repo)
    sh("git", "branch", "-f", "adw/r1/_base", "tmp", cwd=repo)
    await mirror.stop()  # the final sync
    assert sh("git", "rev-parse", "adw/r1/_base", cwd=remote) == sh("git", "rev-parse", "tmp", cwd=repo)
    assert sh("git", "status", "--porcelain", cwd=repo) == "" and errors == []
    assert mirror.status()["branch"] == "adw/ledger" and mirror.status()["last_error"] is None


async def test_restore_brings_back_the_ledger_and_the_run_branches_on_a_fresh_clone(repo, tmp_path):
    git = GitService(repo, repo.parent / "worktrees")
    remote = repo.parent / "remote.git"
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    content = '{"k": "msg", "seq": 1}\n{"k": "ack"}\n'
    (ledger / "r1.jsonl").write_text(content, encoding="utf-8")
    await git.create_branch("adw/r1/_base", "main")
    await git.create_branch("adw/r1/develop.w1/_dept", "main")
    mirror = _mirror(git, ledger, [])
    await mirror.start()
    await mirror.sync()

    clone = tmp_path / "clone"
    sh("git", "clone", "-q", str(remote), str(clone), cwd=tmp_path)
    git2 = GitService(clone, tmp_path / "worktrees2")
    ledger2 = tmp_path / "ledger2"
    errors: list[str] = []
    mirror2 = _mirror(git2, ledger2, errors)
    assert await mirror2.restore() is True
    assert (ledger2 / "r1.jsonl").read_text(encoding="utf-8") == content
    for branch in ("adw/r1/_base", "adw/r1/develop.w1/_dept", "adw/ledger"):
        assert sh("git", "rev-parse", "--verify", branch, cwd=clone) == sh("git", "rev-parse", "--verify", branch, cwd=repo)
    assert await mirror2.restore() is False  # a ledger directory with runs is never overwritten
    assert errors == []
    local = _mirror(GitService(clone, tmp_path / "worktrees3"), tmp_path / "ledger3", errors, remote="nowhere")
    assert await local.restore() is True  # the clone's own mirror branch is a source when the remote is unreachable
    single = tmp_path / "single"
    sh("git", "push", "-q", "origin", "main", cwd=repo)
    sh("git", "clone", "-q", "--single-branch", "--branch", "main", str(remote), str(single), cwd=tmp_path)
    missing = _mirror(GitService(single, tmp_path / "worktrees4"), tmp_path / "ledger4", errors, remote="nowhere")
    assert await missing.restore() is False and errors == []  # nothing to restore is not an error


async def test_mirror_failures_are_reported_never_raised(repo, tmp_path):
    git = GitService(repo, repo.parent / "worktrees")
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n', encoding="utf-8")
    errors: list[str] = []
    mirror = _mirror(git, ledger, errors)
    await mirror.start()
    sh("git", "remote", "set-url", "origin", str(tmp_path / "elsewhere.git"), cwd=repo)
    await mirror.sync()  # the remote was rewritten under us: never push there
    assert mirror.last_error and "changed" in mirror.last_error and len(errors) == 1
    await mirror.sync()
    assert len(errors) == 1  # the same failure is not reported again
    await mirror.stop()

    sh("git", "remote", "add", "dead", str(tmp_path / "nowhere.git"), cwd=repo)
    dead = _mirror(git, ledger, errors, remote="dead")
    await dead.start()
    assert dead.last_commit == mirror.last_commit  # start() reports the branch head the last process left
    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n{"k": "ack"}\n', encoding="utf-8")
    await dead.sync()  # commit works, push fails
    assert dead.last_commit != mirror.last_commit and dead.last_error
    assert dead.status()["last_error"] == dead.last_error and dead.last_sync_at is None
    assert any("push" in e or "nowhere" in e for e in errors)

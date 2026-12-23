"""The ledger mirror: the file ledger and the run branches survive on the remote and come back on a fresh clone."""

from __future__ import annotations

import shutil
from pathlib import Path

from src.gitops.service import GitService
from src.orchestration.mirror import LedgerMirror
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


def _commit_on(remote_clone: Path, branch: str, name: str) -> str:
    """Somebody else (an operator's clone) adds a commit to ``branch`` on the shared remote."""
    sh("git", "fetch", "-q", "origin", branch, cwd=remote_clone)
    sh("git", "checkout", "-q", "-B", branch, "FETCH_HEAD", cwd=remote_clone)
    (remote_clone / name).write_text(name + "\n")
    sh("git", "add", "-A", cwd=remote_clone)
    sh("git", "-c", "user.email=o@example.com", "-c", "user.name=operator", "commit", "-qm", f"operator: {name}",
       cwd=remote_clone)
    sh("git", "push", "-q", "origin", branch, cwd=remote_clone)
    return sh("git", "rev-parse", "HEAD", cwd=remote_clone)


async def test_a_branch_somebody_else_moved_on_the_remote_is_never_overwritten(repo, tmp_path):
    """The second test run: the operator merged a fix into the run branch on the remote, and 46 seconds later
    the mirror's ``push --force adw/*`` put the old head back. Under the lease the remote's commits are taken
    over when the local branch did not diverge, and left alone (and reported) when it did."""
    git = GitService(repo, repo.parent / "worktrees")
    remote = repo.parent / "remote.git"
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n', encoding="utf-8")
    errors: list[str] = []
    mirror = _mirror(git, ledger, errors)
    await mirror.start()
    await git.create_branch("adw/r1/_base", "main")
    await git.create_branch("adw/r1/develop.w1/_dept", "main")
    await mirror.sync()
    first = sh("git", "rev-parse", "adw/r1/_base", cwd=remote)
    operator = tmp_path / "operator"
    sh("git", "clone", "-q", str(remote), str(operator), cwd=tmp_path)

    # 1. the remote moved, this machine did not: the mirror does not put the old head back ...
    merged = _commit_on(operator, "adw/r1/_base", "fix.txt")
    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n{"k": "ack"}\n', encoding="utf-8")  # something to sync
    await mirror.sync()
    assert sh("git", "rev-parse", "adw/r1/_base", cwd=remote) == merged != first
    # ... and takes the remote's commits over (a fast-forward of a branch without a working tree)
    assert sh("git", "rev-parse", "adw/r1/_base", cwd=repo) == merged and errors == [] and mirror.held == {}

    # 2. both sides moved and this machine contains the remote's commits: an ordinary push
    ahead = await git.commit_file("adw/r1/_base", "more.txt", "more\n", "runtime: more")
    await mirror.sync()
    assert sh("git", "rev-parse", "adw/r1/_base", cwd=remote) == ahead

    # 3. both sides moved apart: neither is overwritten, and the mirror says so once
    theirs = _commit_on(operator, "adw/r1/_base", "operator-only.txt")
    ours = await git.commit_file("adw/r1/_base", "runtime-only.txt", "x\n", "runtime: diverged")
    await mirror.sync()
    await mirror.sync()
    assert sh("git", "rev-parse", "adw/r1/_base", cwd=remote) == theirs
    assert sh("git", "rev-parse", "adw/r1/_base", cwd=repo) == ours
    assert list(mirror.held) == ["adw/r1/_base"] and mirror.status()["held"]["adw/r1/_base"]
    assert len([e for e in errors if "adw/r1/_base is not mirrored" in e]) == 1
    # the other branches and the ledger are mirrored all the same
    assert sh("git", "rev-parse", "adw/ledger", cwd=remote) == sh("git", "rev-parse", "adw/ledger", cwd=repo)

    # 4. a branch this machine reset (a REJECT) is still force-pushed: the remote holds what was pushed last
    sh("git", "checkout", "-q", "-b", "tmp", cwd=repo)
    (repo / "x.txt").write_text("x\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "x", cwd=repo)
    sh("git", "checkout", "-q", "main", cwd=repo)
    await git.commit_file("adw/r1/develop.w1/_dept", "d.txt", "d\n", "dept work")
    await mirror.sync()
    sh("git", "branch", "-f", "adw/r1/develop.w1/_dept", "tmp", cwd=repo)
    await mirror.sync()
    assert sh("git", "rev-parse", "adw/r1/develop.w1/_dept", cwd=remote) == sh("git", "rev-parse", "tmp", cwd=repo)
    await mirror.stop()


async def test_a_branch_checked_out_under_an_earlier_worktree_root_is_not_moved_under_its_checkout(repo, tmp_path):
    """The mirror takes the remote's commits over only for a branch without a working tree. Where a branch is
    checked out is asked of git: a checkout made before the worktree root changed is outside this process's root."""
    branch = "adw/r1/develop.w1/core/alice.k1"
    earlier = GitService(repo, tmp_path / "home" / "worktrees" / "project")
    await earlier.create_branch(branch, "main")
    wt = await earlier.ensure_worktree(branch)
    git = GitService(repo, repo / ".adw" / "worktree")
    remote = repo.parent / "remote.git"
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n', encoding="utf-8")
    errors: list[str] = []
    mirror = _mirror(git, ledger, errors)
    await mirror.start()
    await mirror.sync()
    ours = sh("git", "rev-parse", branch, cwd=repo)
    operator = tmp_path / "operator"
    sh("git", "clone", "-q", str(remote), str(operator), cwd=tmp_path)
    theirs = _commit_on(operator, branch, "fix.txt")
    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n{"k": "ack"}\n', encoding="utf-8")  # something to sync
    await mirror.sync()
    assert sh("git", "rev-parse", branch, cwd=repo) == ours != theirs
    assert sh("git", "status", "--porcelain", cwd=wt) == ""  # the checkout still matches its branch
    assert list(mirror.held) == [branch] and sh("git", "rev-parse", branch, cwd=remote) == theirs
    await mirror.stop()


async def test_a_branch_whose_checkout_was_deleted_takes_over_the_commits_of_the_remote(repo, tmp_path):
    """git lists a worktree until ``worktree prune``, also when its directory is gone. Such a branch has no files
    that could fall behind its ref: the mirror fast-forwards it like a branch that was never checked out."""
    branch = "adw/r1/develop.w1/core/alice.k1"
    git = GitService(repo, repo / ".adw" / "worktree")
    await git.create_branch(branch, "main")
    shutil.rmtree(await git.ensure_worktree(branch))
    assert await git.worktree_of(branch) is not None
    remote = repo.parent / "remote.git"
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n', encoding="utf-8")
    errors: list[str] = []
    mirror = _mirror(git, ledger, errors)
    await mirror.start()
    await mirror.sync()
    ours = sh("git", "rev-parse", branch, cwd=repo)
    operator = tmp_path / "operator"
    sh("git", "clone", "-q", str(remote), str(operator), cwd=tmp_path)
    theirs = _commit_on(operator, branch, "fix.txt")
    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n{"k": "ack"}\n', encoding="utf-8")  # something to sync
    await mirror.sync()
    assert sh("git", "rev-parse", branch, cwd=repo) == theirs != ours
    assert mirror.held == {} and errors == []
    await mirror.stop()


async def test_the_lease_survives_a_restart_and_starts_from_what_a_fresh_clone_fetched(repo, tmp_path):
    git = GitService(repo, repo.parent / "worktrees")
    remote = repo.parent / "remote.git"
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    (ledger / "r1.jsonl").write_text('{"k": "msg"}\n', encoding="utf-8")
    mirror = _mirror(git, ledger, [])
    await mirror.start()
    await git.create_branch("adw/r1/_base", "main")
    await mirror.stop()
    pushed = sh("git", "rev-parse", "adw/r1/_base", cwd=remote)
    # what was pushed is kept as a ref of its own: a new process leases against it
    assert sh("git", "rev-parse", "refs/adw-mirror/origin/adw/r1/_base", cwd=repo) == pushed
    operator = tmp_path / "operator"
    sh("git", "clone", "-q", str(remote), str(operator), cwd=tmp_path)
    theirs = _commit_on(operator, "adw/r1/_base", "fix.txt")
    errors: list[str] = []
    again = _mirror(git, ledger, errors)  # the restarted process
    await again.start()
    ours = await git.commit_file("adw/r1/_base", "runtime-only.txt", "x\n", "runtime: diverged")
    await again.sync()
    assert sh("git", "rev-parse", "adw/r1/_base", cwd=remote) == theirs and list(again.held) == ["adw/r1/_base"]
    assert sh("git", "rev-parse", "adw/r1/_base", cwd=repo) == ours
    await again.stop()

    # a fresh clone restores the branches and records them as the remote's state
    fresh = tmp_path / "fresh"
    sh("git", "clone", "-q", str(remote), str(fresh), cwd=tmp_path)
    fresh_git = GitService(fresh, tmp_path / "fresh-worktrees")
    restored = _mirror(fresh_git, tmp_path / "fresh-ledger", [])
    assert await restored.restore()
    assert sh("git", "rev-parse", "refs/adw-mirror/origin/adw/r1/_base", cwd=fresh) == theirs

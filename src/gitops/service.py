"""Git operations used by the runtime.

Only Worker branches get a working tree (``git worktree``). Integration branches
(_base/_dept/_team) are merged without a working tree using
``git merge-tree --write-tree`` + ``commit-tree`` + ``update-ref`` with the old
value as a compare-and-swap guard (https://git-scm.com/docs/git-merge-tree).
Ref-changing operations are serialized with one asyncio lock.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from src.errors import SetupError
from src.gitops import naming
from src.problems import GIT_MISSING

log = logging.getLogger(__name__)

_CONFLICT_MARKER = re.compile(r"^(<{7}|={7}|>{7})( |$)", re.MULTILINE)
RUNTIME_AUTHOR = ("adw-runtime", "adw-runtime@users.noreply.local")
_LIST_RETRIES = 3  # worktrees_snapshot(): attempts at `worktree list` against an entry git is still writing
MIN_GIT = (2, 38)  # `git merge-tree --write-tree` (the merge of every integration branch) exists since 2.38
_AGENT_EMAIL = "adw@users.noreply.local"  # author and committer address of a commit made in an agent's name
_VERSION = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")  # the numbers in the answer of `git --version`
_VERSION_TIMEOUT = 30  # seconds `git --version` may take
_NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0"}  # git fails instead of asking for credentials on the terminal
_WORKTREE_LINE = "worktree "  # `worktree list --porcelain`: the line that starts an entry with its path
_BRANCH_LINE = "branch " + naming.HEADS_PREFIX  # the line of an entry that names its branch
_PARTIAL_ENTRY = "/worktrees/"  # part of git's error about an entry it is still writing; that error is retried
_LIST_RETRY_DELAY = 0.05  # seconds before the first retry of `worktree list`; each later one waits that much longer
_DIR_SEPARATOR = "__"  # stands for "/" of a branch name in the name of its checkout directory
_IGNORE_FILE = ".gitignore"  # written into a worktree root that is inside the repository
_IGNORE_ALL = "*\n"  # its content: git ignores every entry of the directory, this file included
_NOT_IGNORED = 1  # exit status of `git check-ignore` for a path that no ignore rule matches
_ERROR_LINE_MAX = 300  # characters of git's own message quoted when merge-tree fails
_FILE_MODE = "100644"  # a regular file that is not executable
_INDEX_PREFIX = "adw-index-"  # name prefix of the temporary index of a commit made without a working tree
_LOG_LIMIT = 30  # commits `log` lists unless the caller asks for another number
_GIT = "git"  # the executable every command is run with
_FIRST_COMMIT_MESSAGE = "Initial empty commit"  # of the commit ``create_first_commit`` makes
HEAD = "HEAD"  # the commit a working tree is on
_MERGE_HEAD = "MERGE_HEAD"  # the commit being merged into a working tree while a merge is in progress


class GitError(RuntimeError):
    """A git command failed. ``said`` is what git itself printed, when the error comes from ``run``."""

    def __init__(self, message: str, said: str = ""):
        super().__init__(message)
        self.said = said


def git_version(text: str | None = None) -> tuple[int, ...] | None:
    """The version of the host's ``git`` as numbers (``git version 2.39.3 (Apple Git-146)`` -> ``(2, 39, 3)``);
    None when git cannot be run or its answer cannot be read. ``text`` is that answer, for callers that have it."""
    if text is None:
        try:
            text = subprocess.run([_GIT, "--version"], capture_output=True, text=True,
                                  timeout=_VERSION_TIMEOUT).stdout
        except (OSError, subprocess.SubprocessError):
            return None
    found = _VERSION.search(text or "")
    return tuple(int(part) for part in found.groups() if part is not None) if found else None


def require_git(found: tuple[int, ...] | None = None, *, probe: bool = True) -> None:
    """Refuse to start on a git that cannot merge: on an older git a run plans and works, and fails only when
    the first result of a Worker is merged."""
    version = found if found is not None or not probe else git_version()
    if version is None:
        raise SetupError("git을 찾을 수 없거나 git --version이 응답하지 않습니다. git "
                         f"{MIN_GIT[0]}.{MIN_GIT[1]} 이상을 설치하세요.", problem=GIT_MISSING)
    if version[:2] < MIN_GIT:
        raise SetupError(f"설치된 git의 버전({'.'.join(map(str, version))})이 낮습니다. ADW는 브랜치를 병합할 때 "
                         f"git merge-tree --write-tree를 사용하므로 git {MIN_GIT[0]}.{MIN_GIT[1]} 이상이 필요합니다. "
                         "git을 업그레이드한 뒤 다시 시작하세요(Ubuntu: `sudo add-apt-repository ppa:git-core/ppa && "
                         "sudo apt-get update && sudo apt-get install git`).", problem=GIT_MISSING)


@dataclass
class MergeResult:
    merged: bool
    commit: str | None = None
    conflicts: list[str] = field(default_factory=list)
    already_merged: bool = False


class GitService:
    def __init__(self, repo: Path, worktree_root: Path):
        self.repo = repo.resolve()
        self.worktree_root = worktree_root
        self.lock = asyncio.Lock()
        self._branch_locks: dict[str, asyncio.Lock] = {}
        # `worktree add|remove|prune` against `worktree list`: git writes a new entry's files one after another
        # (.git/worktrees/<id>/commondir, gitdir, HEAD), and a listing that runs meanwhile fails with "failed
        # to read .git/worktrees/<id>/commondir". A checkout is slow (seconds on a large tree), so this lock is
        # always taken BEFORE the ref lock and never while holding it: a task waiting for a checkout waits
        # without the ref lock, and the commits and merges of other branches go on meanwhile.
        self._worktree_lock = asyncio.Lock()
        self._root_checked = False  # whether git was asked if it ignores the worktrees of a root inside the repository

    # ------------------------------------------------------------------ plumbing
    async def run(self, *args: str, cwd: Path | None = None, env: dict[str, str] | None = None,
                  check: bool = True, input_text: str | None = None) -> tuple[int, str, str]:
        full_env = {**os.environ, **_NO_PROMPT, **(env or {})}
        proc = await asyncio.create_subprocess_exec(
            _GIT, *args, cwd=str(cwd or self.repo), env=full_env,
            stdin=asyncio.subprocess.PIPE if input_text is not None else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate(input_text.encode() if input_text is not None else None)
        code = proc.returncode or 0
        stdout, stderr = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
        if check and code != 0:
            said = stderr.strip() or stdout.strip()
            raise GitError(f"git {' '.join(args)} failed ({code}): {said}", said)
        return code, stdout, stderr

    async def out(self, *args: str, cwd: Path | None = None) -> str:
        return (await self.run(*args, cwd=cwd))[1].strip()

    @staticmethod
    def author_env(name: str, email: str = _AGENT_EMAIL) -> dict[str, str]:
        return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}

    # ------------------------------------------------------------------ refs
    async def rev(self, ref: str) -> str:
        return await self.out("rev-parse", "--verify", f"{ref}^{{commit}}")

    async def has_commits(self) -> bool:
        """Whether the checked-out branch has a commit (False right after ``git init``)."""
        code, _, _ = await self.run("rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False)
        return code == 0

    async def current_branch(self) -> str | None:
        """The branch that is checked out in the repository; None on a detached HEAD."""
        _, name, _ = await self.run("branch", "--show-current", check=False)
        return name.strip() or None

    async def branch_exists(self, branch: str) -> bool:
        code, _, _ = await self.run("show-ref", "--verify", "--quiet", naming.branch_ref(branch), check=False)
        return code == 0

    async def is_ancestor(self, a: str, b: str) -> bool:
        code, _, _ = await self.run("merge-base", "--is-ancestor", a, b, check=False)
        return code == 0

    async def create_branch(self, branch: str, start: str) -> str:
        """Create ``branch`` at ``start`` unless it already exists (idempotent). Returns its head."""
        async with self.lock:
            if not await self.branch_exists(branch):
                await self.run("branch", branch, start)
            return await self.rev(branch)

    async def reset_branch(self, branch: str, to: str) -> None:
        """Point ``branch`` at ``to``; resets its worktree when it has one.

        Integration branches (the usual callers' targets) never have a worktree: the update-ref takes the ref
        lock only and never waits for another branch's checkout (the worktree lock, held for the whole
        `worktree add`). For any other branch git is asked where it is checked out, so a worktree made under
        an earlier worktree root is reset too; one whose directory was deleted has nothing to reset and only
        its ref moves. The repository's own working tree is the operator's and is left as it is, even when it
        is on ``branch``. Lock order: branch -> worktree -> ref."""
        async with self._branch_locks.setdefault(branch, asyncio.Lock()):
            if naming.is_integration(branch):
                async with self.lock:
                    await self.run("update-ref", naming.branch_ref(branch), await self.rev(to))
                return
            async with self._worktree_lock, self.lock:
                target = await self.rev(to)
                wt = await self._checkout_of(branch)
                if wt is not None and wt.resolve() != self.repo:
                    await self.run("merge", "--abort", cwd=wt, check=False)
                    await self.run("reset", "--hard", target, cwd=wt)
                    await self.run("clean", "-fd", cwd=wt)
                else:
                    await self.run("update-ref", naming.branch_ref(branch), target)

    async def delete_branch(self, branch: str) -> None:
        async with self.lock:
            await self.run("branch", "-D", branch, check=False)

    async def list_branches(self, prefix: str) -> list[str]:
        text = await self.out("for-each-ref", "--format=%(refname:short)", naming.branch_ref(prefix))
        return [line for line in text.splitlines() if line]

    # ------------------------------------------------------------------ worktrees
    def worktree_path(self, branch: str) -> Path:
        """Where a new worktree of ``branch`` is created. One made under an earlier worktree root stays where
        it is: ask ``checkout_of`` for the checkout a branch has."""
        return self.worktree_root / branch.replace("/", _DIR_SEPARATOR)

    def _prepare_root(self) -> None:
        """Create the worktree root. One inside the repository ignores everything it holds, so the checkouts
        are neither untracked files of the repository's own working tree nor staged by ``git add -A`` there."""
        self.worktree_root.mkdir(parents=True, exist_ok=True)
        ignore = self.worktree_root / _IGNORE_FILE
        if self.repo in self.worktree_root.resolve().parents and not ignore.exists():
            ignore.write_text(_IGNORE_ALL, encoding="utf-8")

    async def _report_root(self, checkout: Path) -> None:
        """Warn, once, that the worktrees are untracked files of the repository's own working tree. That is the
        case where ``_prepare_root`` writes no ignore file (the root is the repository itself, or the directory
        has an ignore file already) and no other ignore rule of the repository matches ``checkout``."""
        if self._root_checked or not self.worktree_root.resolve().is_relative_to(self.repo):
            return
        self._root_checked = True
        code, _, _ = await self.run("check-ignore", "--quiet", str(checkout), check=False)
        if code == _NOT_IGNORED:
            log.warning("worktree root %s is inside the repository and git does not ignore the worktrees in it: "
                        "they become untracked files there", self.worktree_root)

    async def _list_worktrees(self) -> dict[str, Path]:
        """``worktree list --porcelain`` parsed (a ``worktree <path>`` line followed by its ``branch
        refs/heads/<name>`` line; detached ones have none). Every caller holds the worktree lock (see
        ``__init__``) except ``worktrees_snapshot``, which lists without it and retries the write window
        instead; a new caller must do one or the other."""
        text = await self.out("worktree", "list", "--porcelain")
        paths: dict[str, Path] = {}
        current: Path | None = None
        for line in text.splitlines():
            if line.startswith(_WORKTREE_LINE):
                current = Path(line[len(_WORKTREE_LINE):])
            elif line.startswith(_BRANCH_LINE) and current is not None:
                paths[line[len(_BRANCH_LINE):]] = current
        return paths

    async def worktrees(self) -> dict[str, Path]:
        """Branch name -> checkout path for every worktree git tracks; waits for a checkout in progress."""
        async with self._worktree_lock:
            return await self._list_worktrees()

    async def worktrees_snapshot(self) -> dict[str, Path]:
        """A read-only listing that never waits for a checkout (the dashboard's branch table, polled every few
        seconds). Without the lock it can meet the few milliseconds in which git has written only part of a new
        entry and fails with "failed to read .git/worktrees/<id>/commondir"; that failure is retried, any other
        GitError is raised at once."""
        for attempt in range(_LIST_RETRIES):
            try:
                return await self._list_worktrees()
            except GitError as exc:
                if _PARTIAL_ENTRY not in str(exc) or attempt == _LIST_RETRIES - 1:
                    raise
                await asyncio.sleep(_LIST_RETRY_DELAY * (attempt + 1))
        raise AssertionError("unreachable")  # the loop returns or raises

    async def worktree_of(self, branch: str) -> Path | None:
        return (await self.worktrees()).get(branch)

    async def _checkout_of(self, branch: str) -> Path | None:
        """Where ``branch`` is checked out; None when it has no worktree or the directory of the one git lists
        was deleted (git keeps such an entry until ``worktree prune``). The caller holds the worktree lock."""
        path = (await self._list_worktrees()).get(branch)
        return path if path is not None and path.exists() else None

    async def checkout_of(self, branch: str) -> Path | None:
        """``_checkout_of`` for a caller without the worktree lock; waits for a checkout in progress."""
        async with self._worktree_lock:
            return await self._checkout_of(branch)

    async def worktree_run(self, *args: str, check: bool = True) -> tuple[int, str, str]:
        """``git worktree <args>`` (add, remove, prune) under the worktree lock, so it never overlaps a listing."""
        async with self._worktree_lock:
            return await self.run("worktree", *args, check=check)

    async def ensure_worktree(self, branch: str) -> Path:
        """The worktree of ``branch``, created when missing. The checkout (``worktree add``, seconds on a
        large tree) runs outside the ref lock under the per-branch and worktree locks: git protects a worktree
        being created from ``prune`` with its ``locked`` marker, other checkouts and listings wait for it,
        and other branches' commits and merges are not held up meanwhile."""
        async with self._branch_locks.setdefault(branch, asyncio.Lock()), self._worktree_lock:
            async with self.lock:
                existing = await self._checkout_of(branch)
                if existing is not None:
                    return existing
                await self.run("worktree", "prune")
                path = self.worktree_path(branch)
                if path.exists():
                    await asyncio.to_thread(shutil.rmtree, path)
                self._prepare_root()
            await self.run("worktree", "add", str(path), branch)  # ref lock released, worktree lock kept
            await self._report_root(path)
            return path

    async def remove_worktrees(self, branches: list[str]) -> None:
        """``remove_worktree`` for many branches with one ``worktree list`` (the run's cleanup).

        Each branch is removed under its own lock and the worktree lock, taken before the ref lock like
        ``ensure_worktree`` does, so a checkout still in progress (``worktree add`` outside the ref lock, during
        a run's cancellation) is never deleted from under git; the listing is refreshed for a branch whose
        checkout appeared meanwhile."""
        paths = await self.worktrees()
        for branch in branches:
            async with self._branch_locks.setdefault(branch, asyncio.Lock()), self._worktree_lock, self.lock:
                wt = paths.get(branch)
                if wt is None and self.worktree_path(branch).exists():
                    wt = (await self._list_worktrees()).get(branch)
                if wt is not None:
                    await self.run("worktree", "remove", "--force", str(wt), check=False)
                await asyncio.to_thread(shutil.rmtree, self.worktree_path(branch), ignore_errors=True)

    async def remove_worktree(self, branch: str) -> None:
        """Remove the branch's worktree, including a directory left at its path after git stopped
        tracking it (e.g. recreated by a turn that was still writing when the run was cancelled)."""
        await self.remove_worktrees([branch])

    async def commit_all(self, worktree: Path, message: str, author: str,
                         protected: tuple[str, ...] = ()) -> str | None:
        """Stage everything in ``worktree`` and commit; returns the new sha or None when clean.

        ``protected`` paths are put back to the version the commit is based on (``MERGE_HEAD``
        while a merge is in progress, so updates coming from the parent branch are kept), which
        also catches changes made by commands such as a test run rather than by the file tools.
        """
        async with self.lock:
            await self.run("add", "-A", cwd=worktree)
            merging = (await self.run("rev-parse", "-q", "--verify", _MERGE_HEAD, cwd=worktree, check=False))[0] == 0
            ref = _MERGE_HEAD if merging else HEAD
            if protected:  # one diff for every protected path instead of one per path
                changed = await self.out("diff", "--cached", "--name-only", ref, "--", *protected, cwd=worktree)
                for path in changed.splitlines():
                    if path.strip():
                        log.warning("discarding a change to runtime-owned %s in %s", path.strip(), worktree)
                        await self.restore_file(worktree, path.strip(), ref)
            code, _, _ = await self.run("diff", "--cached", "--quiet", cwd=worktree, check=False)
            if code == 0 and not merging:
                return None
            await self.run("commit", "--no-verify", "-m", message, cwd=worktree, env=self.author_env(author))
            return await self.out("rev-parse", HEAD, cwd=worktree)

    async def changed_files(self, worktree: Path) -> list[str]:
        """Every path ``commit_all`` would commit from ``worktree`` right now: modified, deleted, renamed (both
        names) and new files that are not ignored."""
        out = (await self.run("status", "--porcelain=v1", "-z", "--untracked-files=all", cwd=worktree))[1]
        entries = out.split("\0")
        files: set[str] = set()
        i = 0
        while i < len(entries):
            entry = entries[i]
            i += 1
            if len(entry) < 4:
                continue
            files.add(entry[3:])
            if entry[0] in "RC" and i < len(entries):  # a rename or copy: the next entry is the original path
                files.add(entries[i])
                i += 1
        return sorted(files)

    async def untracked_files(self, worktree: Path) -> list[str]:
        """The new files of ``worktree`` that git does not know and does not ignore."""
        out = (await self.run("ls-files", "--others", "--exclude-standard", "-z", cwd=worktree))[1]
        return sorted(name for name in out.split("\0") if name)

    async def discard(self, worktree: Path, paths: list[str]) -> None:
        """Undo the uncommitted change to each of ``paths``: a tracked file returns to its committed version, a
        new one is removed."""
        for path in paths:
            await self.restore_file(worktree, path)

    async def holds(self, worktree: Path, path: str, ref: str = HEAD) -> bool:
        """True when ``ref``, as ``worktree`` resolves it, has ``path``."""
        return (await self.run("cat-file", "-e", f"{ref}:{path}", cwd=worktree, check=False))[0] == 0

    async def restore_file(self, worktree: Path, path: str, ref: str = HEAD) -> bool:
        """Put ``path`` of ``worktree`` back to what ``ref`` holds, in the index and on disk: the version of
        ``ref``, or no file when ``ref`` has none. Returns whether ``ref`` holds it."""
        held = await self.holds(worktree, path, ref)
        if held:
            await self.run("checkout", ref, "--", path, cwd=worktree)
        else:
            await self.run("rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", path, cwd=worktree)
            (worktree / path).unlink(missing_ok=True)
        return held

    # ------------------------------------------------------------------ merging
    async def merge(self, target: str, source: str, message: str) -> MergeResult:
        """Merge ``source`` into branch ``target`` without a working tree."""
        async with self.lock:
            target_head = await self.rev(target)
            source_head = await self.rev(source)
            if await self.is_ancestor(source_head, target_head):
                return MergeResult(merged=True, commit=target_head, already_merged=True)
            tree, conflicts = await self._merge_tree(target, target_head, source, source_head)
            if tree is None:
                return MergeResult(merged=False, conflicts=conflicts)
            commit = await self.out_env(
                RUNTIME_AUTHOR, "commit-tree", tree, "-p", target_head, "-p", source_head, "-m", message
            )
            await self.run("update-ref", naming.branch_ref(target), commit, target_head)
            return MergeResult(merged=True, commit=commit)

    async def can_merge(self, target: str, source: str) -> MergeResult:
        """``merge`` without writing anything: the same answer ``merge`` would give (conflicts, or ``GitError``
        when merge-tree itself fails), so a reviewer is not consulted about a merge that cannot happen."""
        async with self.lock:
            target_head, source_head = await self.rev(target), await self.rev(source)
            if await self.is_ancestor(source_head, target_head):
                return MergeResult(merged=True, already_merged=True)
            tree, conflicts = await self._merge_tree(target, target_head, source, source_head)
            return MergeResult(merged=tree is not None, conflicts=conflicts)

    async def _merge_tree(self, target: str, target_head: str, source: str, source_head: str
                          ) -> tuple[str | None, list[str]]:
        """``(tree, [])`` when the two heads merge cleanly, ``(None, conflicted paths)`` when not."""
        code, stdout, stderr = await self.run(
            "merge-tree", "--write-tree", "--name-only", "--no-messages", target_head, source_head, check=False
        )
        lines = stdout.splitlines()
        if code == 1 and lines:  # conflicts: the tree id, then the conflicted paths
            return None, [p for p in lines[1:] if p.strip()]
        if code != 0 or not lines:  # also exit code 1 without a tree: a head that is "not something we can merge"
            # what git said belongs in the error: "merge-tree failed" alone hid an unknown option for 81 failures
            said = (stderr.strip() or stdout.strip()).splitlines()
            raise GitError(f"merge-tree failed for {target} <- {source} (exit code {code})"
                           + (f": {said[0][:_ERROR_LINE_MAX]}" if said else ""))
        return lines[0].strip(), []

    async def merge_into_worktree(self, worktree: Path, ref: str, author: str) -> list[str]:
        """``git merge ref`` inside a worker worktree. Returns conflicted paths (empty → merged & committed)."""
        async with self.lock:
            code, stdout, stderr = await self.run(
                # --no-verify: like commit_all, the runtime's own commits do not run the project's hooks
                # (a husky pre-merge-commit hook needs node_modules the worktree does not have)
                "merge", "--no-ff", "--no-edit", "--no-verify", ref, cwd=worktree, env=self.author_env(author),
                check=False
            )
            if code == 0:
                return []
            text = await self.out("diff", "--name-only", "--diff-filter=U", cwd=worktree)
            conflicts = [p for p in text.splitlines() if p]
            if not conflicts:  # failed for another reason (dirty tree, bad ref, ...): report it
                await self.run("merge", "--abort", cwd=worktree, check=False)
                raise GitError(f"git merge {ref} failed in {worktree}: {stderr.strip() or stdout.strip()}")
            return conflicts

    @staticmethod
    def files_with_markers(worktree: Path, paths: list[str]) -> list[str]:
        bad = []
        for p in paths:
            f = worktree / p
            if f.exists() and _CONFLICT_MARKER.search(f.read_text(encoding="utf-8", errors="replace")):
                bad.append(p)
        return bad

    async def out_env(self, author: tuple[str, str], *args: str) -> str:
        return (await self.run(*args, env=self.author_env(*author)))[1].strip()

    # ------------------------------------------------------------------ system commits
    async def create_first_commit(self) -> str:
        """Give a repository without a commit an empty first one and return it. The commit holds no file: it is
        built from the empty tree, so files that are staged or lie in the folder stay as they are. A run
        branches from a commit, so a repository right after ``git init`` cannot start one."""
        async with self.lock:
            if await self.has_commits():
                raise GitError("the repository already has a commit", "the repository already has a commit")
            tree = (await self.run("mktree", input_text=""))[1].strip()
            commit = await self.out_env(RUNTIME_AUTHOR, "commit-tree", tree, "-m", _FIRST_COMMIT_MESSAGE)
            await self.run("update-ref", "HEAD", commit)
            return commit

    async def commit_file(self, branch: str, path: str, content: str, message: str) -> str:
        """Commit one file onto ``branch`` without a working tree (runtime system commit)."""
        async with self.lock:
            head = await self.rev(branch)
            fd, index = tempfile.mkstemp(prefix=_INDEX_PREFIX)
            os.close(fd)
            os.unlink(index)
            env = {"GIT_INDEX_FILE": index, **self.author_env(*RUNTIME_AUTHOR)}
            try:
                await self.run("read-tree", head, env=env)
                blob = (await self.run("hash-object", "-w", "--stdin", input_text=content))[1].strip()
                await self.run("update-index", "--add", "--cacheinfo", f"{_FILE_MODE},{blob},{path}", env=env)
                tree = (await self.run("write-tree", env=env))[1].strip()
                if tree == await self.out("rev-parse", f"{head}^{{tree}}"):
                    return head
                commit = (await self.run("commit-tree", tree, "-p", head, "-m", message, env=env))[1].strip()
                await self.run("update-ref", naming.branch_ref(branch), commit, head)
                return commit
            finally:
                if os.path.exists(index):
                    os.unlink(index)

    # ------------------------------------------------------------------ reads
    async def read_file(self, ref: str, path: str) -> str | None:
        code, stdout, _ = await self.run("show", f"{ref}:{path}", check=False)
        return stdout if code == 0 else None

    async def diff(self, base: str, head: str, path: str | None = None, stat: bool = False) -> str:
        args = ["diff", "--stat" if stat else "--patch", f"{base}...{head}"]
        if path:
            args += ["--", path]
        return await self.out(*args)

    async def list_files(self, ref: str) -> list[str]:
        return [p for p in (await self.out("ls-tree", "-r", "--name-only", ref)).splitlines() if p]

    async def grep(self, ref: str, pattern: str) -> str:
        code, stdout, _ = await self.run("grep", "-n", "-I", "-e", pattern, ref, "--", check=False)
        return stdout if code == 0 else ""

    async def log(self, rev_range: str, limit: int = _LOG_LIMIT) -> str:
        return await self.out("log", "--oneline", f"-{limit}", rev_range)

    # ------------------------------------------------------------------ remote
    async def push(self, remote: str, branch: str) -> None:
        await self.run("push", "-u", remote, f"{branch}:{branch}")

    async def remote_url(self, remote: str) -> str | None:
        code, stdout, _ = await self.run("remote", "get-url", remote, check=False)
        return stdout.strip() if code == 0 else None

"""Back the file ledger up to a branch of the project's remote, together with the run branches.

Nothing else persists a run: the ledger directory (``messenger.type: file``) and the local ``adw/<run>/...``
branches are the whole state. On a machine that can be replaced (a cloud container) both are copied to the
project's remote by this mirror and brought back at start: the ledger directory as the tree of an orphan branch
(``messenger.file.mirror.branch``, default ``adw/ledger``) and the run branches as themselves. The mirror never
raises into the runtime: a failure is logged, kept in ``status()`` and appended to the runtime's error list.

Pushes are made under a lease. The mirror remembers what it pushed last for every branch (a ref under
``refs/adw-mirror/<remote>/``, so a restart keeps it) and overwrites a remote branch only while the remote still
holds exactly that. A branch somebody else moved on the remote (an operator merging a fix into the run branch)
is never overwritten: when the local branch did not diverge it is fast-forwarded to the remote's commits,
otherwise both sides are left alone and the conflict is reported. The mirror used to push the whole ``adw/*``
namespace with ``--force`` and undid such a merge 46 seconds after it was made.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adw.gitops.service import RUNTIME_AUTHOR, GitService
from adw.messaging.file_transport import LOCK_NAME

log = logging.getLogger(__name__)

FINAL_SYNC_SECONDS = 30.0
PUSH_CHUNK = 100  # refs per `git push` (a first sync of a long run has hundreds)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class LedgerMirror:
    def __init__(self, git: GitService, ledger_dir: Path, *, remote: str, branch: str, interval: float,
                 push_branches: bool, errors: list[str]) -> None:
        self.git = git
        self.ledger_dir = Path(ledger_dir)
        self.remote = remote
        self.branch = branch
        self.interval = interval
        self.push_branches = push_branches
        self.errors = errors
        self._task: asyncio.Task | None = None
        self._remote_url: str | None = None
        self._git_dir: str | None = None
        self.last_sync_at: str | None = None
        self.last_commit: str | None = None
        self.last_error: str | None = None
        self.held: dict[str, str] = {}  # branch -> why it is neither pushed nor adopted (diverged from the remote)

    # ------------------------------------------------------------------ lifecycle
    async def restore(self) -> bool:
        """Before the messenger starts: when the ledger directory holds no run, fetch the mirror branch and
        write its files back, and fetch the run branches the remote has. Returns whether files were restored."""
        try:
            if self.ledger_dir.is_dir() and any(self.ledger_dir.glob("*.jsonl")):
                return False
            await self.git.run("fetch", "--quiet", self.remote, f"+refs/heads/{self.branch}:refs/heads/{self.branch}",
                               check=False)
            await self.git.run("fetch", "--quiet", self.remote, "refs/heads/adw/*:refs/heads/adw/*", check=False)
            for ref, sha in (await self._refs("refs/heads/adw/")).items():  # the lease starts from what was fetched
                await self._record(ref[len("refs/heads/"):], sha)
            code, _, _ = await self.git.run("rev-parse", "--verify", "-q", f"refs/heads/{self.branch}^{{commit}}",
                                            check=False)
            if code != 0:
                log.debug("ledger mirror: no %s on %s; nothing to restore", self.branch, self.remote)
                return False
            restored = 0
            self.ledger_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            for name in await self.git.list_files(self.branch):
                if "/" in name or not name.endswith(".jsonl"):
                    continue  # the ledger is flat: one file per run
                content = await self.git.read_file(self.branch, name)
                if content is None:
                    continue
                (self.ledger_dir / name).write_text(content, encoding="utf-8")
                restored += 1
            log.info("ledger mirror: restored %d run file(s) from %s", restored, self.branch)
            return restored > 0
        except Exception as exc:  # noqa: BLE001 - a restore failure must not stop the runtime
            self._fail(f"restore: {exc}")
            return False

    async def start(self) -> None:
        self._remote_url = await self.git.remote_url(self.remote)
        if self._remote_url is None:
            log.warning("ledger mirror: remote %r is not configured; the ledger is not mirrored", self.remote)
            return
        self._git_dir = await self.git.out("rev-parse", "--absolute-git-dir")
        code, out, _ = await self.git.run("rev-parse", "--verify", "-q", f"refs/heads/{self.branch}^{{commit}}",
                                          check=False)
        if code == 0:
            self.last_commit = out.strip()  # the head the last process left (restored or local)
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            await self.sync()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._remote_url is not None:
            try:
                await asyncio.wait_for(self.sync(), FINAL_SYNC_SECONDS)
            except TimeoutError:
                self._fail("final sync timed out")

    def status(self) -> dict[str, Any]:
        return {"enabled": True, "branch": self.branch, "remote": self.remote, "last_sync_at": self.last_sync_at,
                "last_commit": self.last_commit, "last_error": self.last_error, "held": dict(self.held)}

    # ------------------------------------------------------------------ sync
    async def sync(self) -> None:
        """Commit the ledger directory to the mirror branch and push it with the run branches."""
        try:
            commit = await self._commit()
            if commit:
                self.last_commit = commit
            await self._push()
            self.last_sync_at = _now()
            self.last_error = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - logged and shown in health(); the runtime goes on
            self._fail(str(exc))

    async def _commit(self) -> str | None:
        """A commit of the ledger directory on the mirror branch (without touching the project's work tree or
        index); ``None`` when the directory is unchanged since the last one."""
        if not self.ledger_dir.is_dir():
            return None
        if self._git_dir is None:
            self._git_dir = await self.git.out("rev-parse", "--absolute-git-dir")
        async with self.git.lock:
            code, out, _ = await self.git.run("rev-parse", "--verify", "-q", f"refs/heads/{self.branch}^{{commit}}",
                                              check=False)
            head = out.strip() if code == 0 else None
            fd, index = tempfile.mkstemp(prefix="adw-ledger-index-")
            os.close(fd)
            os.unlink(index)
            env = {"GIT_INDEX_FILE": index, "GIT_DIR": self._git_dir, "GIT_WORK_TREE": str(self.ledger_dir),
                   **self.git.author_env(*RUNTIME_AUTHOR)}
            try:
                await self.git.run("add", "--force", "-A", "--", ".", f":(exclude){LOCK_NAME}",
                                   cwd=self.ledger_dir, env=env)
                tree = (await self.git.run("write-tree", cwd=self.ledger_dir, env=env))[1].strip()
                if head is not None and tree == await self.git.out("rev-parse", f"{head}^{{tree}}"):
                    return None
                parents = ["-p", head] if head is not None else []
                commit = (await self.git.run("commit-tree", tree, *parents, "-m", f"adw: ledger sync {_now()}",
                                             cwd=self.ledger_dir, env=env))[1].strip()
                await self.git.run("update-ref", f"refs/heads/{self.branch}", commit, *([head] if head else []))
                return commit
            finally:
                if os.path.exists(index):
                    os.unlink(index)

    # ------------------------------------------------------------------ push under a lease
    def _pushed_ref(self, branch: str) -> str:
        return f"refs/adw-mirror/{self.remote}/{branch}"

    async def _refs(self, prefix: str) -> dict[str, str]:
        out = await self.git.out("for-each-ref", "--format=%(refname) %(objectname)", prefix)
        return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)

    async def _remote_heads(self, pattern: str) -> dict[str, str]:
        out = await self.git.out("ls-remote", self.remote, pattern)
        heads: dict[str, str] = {}
        for line in out.splitlines():
            sha, _, ref = line.partition("\t")
            if ref.startswith("refs/heads/"):
                heads[ref[len("refs/heads/"):]] = sha.strip()
        return heads

    async def _is_ancestor(self, a: str, b: str) -> bool:
        """``a`` is reachable from ``b``; False also when an object is not here (it is fetched before asking)."""
        code, _, _ = await self.git.run("merge-base", "--is-ancestor", a, b, check=False)
        return code == 0

    async def _push(self) -> None:
        current = await self.git.remote_url(self.remote)
        if current != self._remote_url:  # the same guard as Runtime.deliver: never push to a rewritten remote
            raise RuntimeError(f"remote {self.remote!r} changed ({self._remote_url} -> {current}); not pushing")
        prefix = "refs/heads/adw/" if self.push_branches else f"refs/heads/{self.branch}"
        local = {ref[len("refs/heads/"):]: sha for ref, sha in (await self._refs(prefix)).items()}
        if not local:
            return
        base = self._pushed_ref("")
        pushed = {ref[len(base):]: sha for ref, sha in (await self._refs(base)).items()}
        if all(pushed.get(branch) == sha for branch, sha in local.items()):
            return  # nothing moved here since the last push (the remote is asked only when something did)
        remote = await self._remote_heads("refs/heads/adw/*" if self.push_branches else f"refs/heads/{self.branch}")
        specs: list[tuple[str, str, str | None]] = []  # (branch, local sha, what the remote must still hold)
        held: dict[str, str] = {}
        for branch, sha in sorted(local.items()):
            theirs = remote.get(branch)
            known = pushed.get(branch)
            if theirs == sha:
                await self._record(branch, sha)
                continue
            if theirs is None or theirs == known:
                if known != sha or theirs is None:
                    specs.append((branch, sha, theirs))  # ours to move: new, advanced, or reset by a REJECT
                continue
            if known is None and not pushed:
                # No record at all: the first sync of a clone that predates the lease. What the remote holds was
                # pushed by the mirror before, so it is taken over once; from here on the lease applies.
                specs.append((branch, sha, theirs))
                continue
            # The remote moved and it was not us.
            await self.git.run("fetch", "--quiet", self.remote, f"refs/heads/{branch}", check=False)
            if await self._is_ancestor(theirs, sha):
                specs.append((branch, sha, theirs))  # we already contain it: an ordinary fast-forward
            elif await self._is_ancestor(sha, theirs) and not self.git.worktree_path(branch).exists():
                async with self.git.lock:
                    await self.git.run("update-ref", f"refs/heads/{branch}", theirs, sha)
                await self._record(branch, theirs)
                log.info("ledger mirror: %s fast-forwarded to %s from %s", branch, theirs[:12], self.remote)
            else:
                held[branch] = (f"{self.remote} has {theirs[:12]}, which this machine did not push and does not "
                                f"contain (local {sha[:12]}); neither side is overwritten")
        for i in range(0, len(specs), PUSH_CHUNK):
            chunk = specs[i:i + PUSH_CHUNK]
            leases = [f"--force-with-lease=refs/heads/{b}:{expect or ''}" for b, _, expect in chunk]
            # the lease is what makes the force safe: a branch that moved on the remote since ls-remote (or
            # since our last push) is rejected by the server instead of being overwritten; never --prune
            await self.git.run("push", "--quiet", *leases, self.remote,
                               *[f"+{sha}:refs/heads/{b}" for b, sha, _ in chunk])
            for branch, sha, _ in chunk:
                await self._record(branch, sha)
        for branch, why in held.items():
            if self.held.get(branch) != why:
                self.errors.append(f"ledger mirror: {branch} is not mirrored: {why}")
                log.warning("ledger mirror: %s is not mirrored: %s", branch, why)
        self.held = held

    async def _record(self, branch: str, sha: str) -> None:
        await self.git.run("update-ref", self._pushed_ref(branch), sha)

    def _fail(self, message: str) -> None:
        log.warning("ledger mirror: %s", message)
        if message != self.last_error:
            self.errors.append(f"ledger mirror: {message}")
        self.last_error = message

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
otherwise both sides are left alone and the conflict is reported.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from src.clock import utc_now
from src.gitops import naming
from src.gitops.service import RUNTIME_AUTHOR, GitService
from src.messaging.file_transport import LEDGER_DIR_MODE, LEDGER_SUFFIX, LOCK_NAME

log = logging.getLogger(__name__)

_FINAL_SYNC_SECONDS = 30.0
_PUSH_CHUNK = 100  # refs per `git push` (a first sync of a long run has hundreds)
_RUN_HEADS = naming.branch_ref(naming.BRANCH_NAMESPACE)  # ``refs/heads/adw/``: the branches of every run
_RUN_HEADS_GLOB = _RUN_HEADS + "*"
_LEASE_NAMESPACE = "refs/adw-mirror/"  # refs that keep what was pushed last, by remote and branch
_INDEX_PREFIX = "adw-ledger-index-"  # name prefix of the temporary index of a ledger commit
_SYNC_MESSAGE = "adw: ledger sync {at}"
_SHORT_ID = 12  # characters of a commit id quoted in logs and reports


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

    @property
    def _mirror_ref(self) -> str:
        """The full ref name of the mirror branch."""
        return naming.branch_ref(self.branch)

    # ------------------------------------------------------------------ lifecycle
    async def restore(self) -> bool:
        """Before the messenger starts: when the ledger directory holds no run, fetch the mirror branch and
        write its files back, and fetch the run branches the remote has. Returns whether files were restored."""
        try:
            if self.ledger_dir.is_dir() and any(self.ledger_dir.glob(f"*{LEDGER_SUFFIX}")):
                return False
            await self.git.run("fetch", "--quiet", self.remote, f"+{self._mirror_ref}:{self._mirror_ref}",
                               check=False)
            await self.git.run("fetch", "--quiet", self.remote, f"{_RUN_HEADS_GLOB}:{_RUN_HEADS_GLOB}", check=False)
            for ref, sha in (await self._refs(_RUN_HEADS)).items():  # the lease starts from what was fetched
                await self._record(ref.removeprefix(naming.HEADS_PREFIX), sha)
            code, _, _ = await self.git.run("rev-parse", "--verify", "-q", f"{self._mirror_ref}^{{commit}}",
                                            check=False)
            if code != 0:
                log.debug("ledger mirror: no %s on %s; nothing to restore", self.branch, self.remote)
                return False
            restored = 0
            self.ledger_dir.mkdir(parents=True, exist_ok=True, mode=LEDGER_DIR_MODE)
            for name in await self.git.list_files(self.branch):
                if "/" in name or not name.endswith(LEDGER_SUFFIX):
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
        code, out, _ = await self.git.run("rev-parse", "--verify", "-q", f"{self._mirror_ref}^{{commit}}",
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
                await asyncio.wait_for(self.sync(), _FINAL_SYNC_SECONDS)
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
            self.last_sync_at = utc_now()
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
            code, out, _ = await self.git.run("rev-parse", "--verify", "-q", f"{self._mirror_ref}^{{commit}}",
                                              check=False)
            head = out.strip() if code == 0 else None
            fd, index = tempfile.mkstemp(prefix=_INDEX_PREFIX)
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
                commit = (await self.git.run("commit-tree", tree, *parents, "-m", _SYNC_MESSAGE.format(at=utc_now()),
                                             cwd=self.ledger_dir, env=env))[1].strip()
                await self.git.run("update-ref", self._mirror_ref, commit, *([head] if head else []))
                return commit
            finally:
                if os.path.exists(index):
                    os.unlink(index)

    # ------------------------------------------------------------------ push under a lease
    def _pushed_ref(self, branch: str) -> str:
        return f"{_LEASE_NAMESPACE}{self.remote}/{branch}"

    async def _refs(self, prefix: str) -> dict[str, str]:
        out = await self.git.out("for-each-ref", "--format=%(refname) %(objectname)", prefix)
        return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)

    async def _remote_heads(self, pattern: str) -> dict[str, str]:
        out = await self.git.out("ls-remote", self.remote, pattern)
        heads: dict[str, str] = {}
        for line in out.splitlines():
            sha, _, ref = line.partition("\t")
            branch = naming.branch_of(ref)
            if branch is not None:
                heads[branch] = sha.strip()
        return heads

    async def _push(self) -> None:
        current = await self.git.remote_url(self.remote)
        if current != self._remote_url:  # the same guard as Runtime.deliver: never push to a rewritten remote
            raise RuntimeError(f"remote {self.remote!r} changed ({self._remote_url} -> {current}); not pushing")
        prefix = _RUN_HEADS if self.push_branches else self._mirror_ref
        local = {ref.removeprefix(naming.HEADS_PREFIX): sha for ref, sha in (await self._refs(prefix)).items()}
        if not local:
            return
        base = self._pushed_ref("")
        pushed = {ref[len(base):]: sha for ref, sha in (await self._refs(base)).items()}
        if all(pushed.get(branch) == sha for branch, sha in local.items()):
            return  # nothing moved here since the last push (the remote is asked only when something did)
        remote = await self._remote_heads(_RUN_HEADS_GLOB if self.push_branches else self._mirror_ref)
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
            # The remote moved and it was not us. Its commit is fetched first: is_ancestor is also False for a
            # commit that is not here.
            await self.git.run("fetch", "--quiet", self.remote, naming.branch_ref(branch), check=False)
            if await self.git.is_ancestor(theirs, sha):
                specs.append((branch, sha, theirs))  # we already contain it: an ordinary fast-forward
            elif await self.git.is_ancestor(sha, theirs) and await self.git.checkout_of(branch) is None:
                async with self.git.lock:
                    await self.git.run("update-ref", naming.branch_ref(branch), theirs, sha)
                await self._record(branch, theirs)
                log.info("ledger mirror: %s fast-forwarded to %s from %s", branch, theirs[:_SHORT_ID], self.remote)
            else:
                held[branch] = (f"{self.remote} has {theirs[:_SHORT_ID]}, which this machine did not push and does "
                                f"not contain (local {sha[:_SHORT_ID]}); neither side is overwritten")
        for i in range(0, len(specs), _PUSH_CHUNK):
            chunk = specs[i:i + _PUSH_CHUNK]
            leases = [f"--force-with-lease={naming.branch_ref(b)}:{expect or ''}" for b, _, expect in chunk]
            # the lease is what makes the force safe: a branch that moved on the remote since ls-remote (or
            # since our last push) is rejected by the server instead of being overwritten; never --prune
            await self.git.run("push", "--quiet", *leases, self.remote,
                               *[f"+{sha}:{naming.branch_ref(b)}" for b, sha, _ in chunk])
            for branch, sha, _ in chunk:
                await self._record(branch, sha)
        for branch, why in held.items():
            if self.held.get(branch) != why:
                self.errors.append(f"ledger mirror: {branch} is not mirrored: {why}")
                log.warning("ledger mirror: %s is not mirrored: %s", branch, why)
        self.held = held

    async def _record(self, branch: str, sha: str) -> None:
        await self.git.run("update-ref", self._pushed_ref(branch), sha)

    async def forget_branches(self, branches: list[str]) -> None:
        """Drop what the mirror remembers of ``branches``, which were deleted here with their run. Their copies on
        the remote stay: the mirror pushes the branches that exist and never deletes one on the remote."""
        for branch in branches:
            await self.git.run("update-ref", "-d", self._pushed_ref(branch), check=False)
            self.held.pop(branch, None)

    def _fail(self, message: str) -> None:
        log.warning("ledger mirror: %s", message)
        if message != self.last_error:
            self.errors.append(f"ledger mirror: {message}")
        self.last_error = message

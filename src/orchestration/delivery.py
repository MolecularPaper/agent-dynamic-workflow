"""Final checks and delivery of a run, and the worktrees its branches hold.

``Delivery`` runs the check commands of a run on a revision, resolves the branch a run's pull request
targets, pushes the run branch and opens the pull request, and removes the worktrees (and the merged
intermediate branches) a run no longer needs, or every branch of a run the operator deletes.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from pathlib import Path
from typing import TypedDict

from src.config import AdwConfig
from src.domain.address import KIND_LEADER, is_kind
from src.domain.envelope import MsgType
from src.domain.work import RunView
from src.gitops import naming
from src.gitops.pr import PullRequestCreator
from src.gitops.service import GitError, GitService
from src.i18n import t
from src.orchestration.context import RunContext
from src.tools.shell import allowed_argv, command_runner

log = logging.getLogger(__name__)
_CHECK_OUTPUT_CHARS = 4000  # tail of a check command's output kept in the FINAL_REPORT
_CHECKS_DIR_PREFIX = "adw-checks-"  # name prefix of the temporary worktree the final checks run in
_NOT_RUN = "not run"  # start of the output reported for a check command that was not run


class CheckResult(TypedDict):
    """One final-check command as reported in the FINAL_REPORT payload. ``exit_code`` is None when the command
    was not run (the allow-list refuses it, or it could not be started); ``output`` then says why."""

    command: str
    exit_code: int | None
    output: str


class Delivery:
    """The final checks, the push and pull request, and the worktree clean-up of the runs of one repository."""

    def __init__(self, *, config: AdwConfig, git: GitService, pr_creator: PullRequestCreator | None) -> None:
        self.cfg = config
        self.git = git
        self.pr_creator = pr_creator

    async def run_checks(self, ref: str, commands: list[str]) -> list[CheckResult]:
        """Run ``commands`` (the check commands of the run's dispatch plan) in a detached checkout of ``ref``.
        They come from a model, so each passes the rule of a Worker's ``run_command`` (``allowed_argv``) here as
        well as when the plan was taken: the allow-list may have changed since. A command that is refused or
        cannot be started (its program is missing) is reported as not run instead of failing the caller."""
        if not commands:
            return []
        path = Path(tempfile.mkdtemp(prefix=_CHECKS_DIR_PREFIX))
        results: list[CheckResult] = []
        runner = command_runner(self.cfg.tools.sandbox)  # the checks run where the Workers' commands run
        try:
            await self.git.worktree_run("add", "--detach", str(path), ref)
            for cmd in commands:
                try:
                    argv = allowed_argv(cmd, self.cfg.tools.allowed_commands)
                    code, output = await runner(argv, path, self.cfg.tools.command_timeout)
                except (ValueError, OSError) as exc:  # ToolDenied is a PermissionError, a missing program an OSError
                    results.append({"command": cmd, "exit_code": None, "output": f"{_NOT_RUN}: {exc}"})
                    continue
                results.append({"command": cmd, "exit_code": code, "output": output[-_CHECK_OUTPUT_CHARS:]})
        finally:
            # `worktree remove` untracks it; the directory is removed either way (a failed `add` leaves the
            # empty mkdtemp directory behind, a failed `remove` the checkout).
            await self.git.worktree_run("remove", "--force", str(path), check=False)
            await asyncio.to_thread(shutil.rmtree, path, ignore_errors=True)
        return results

    async def pr_base(self, base: str) -> str:
        """The branch name the run's PR targets. A local branch is used as given; a remote-tracking branch
        (``origin/feature``, no local branch) is recorded by its branch name, which is what the PR API wants;
        any other revision (HEAD, a SHA, a tag) is fine for a local run but cannot be a PR base."""
        full = await self.git.out("rev-parse", "--symbolic-full-name", base)
        branch = naming.branch_of(full)  # `HEAD` on a checked-out branch means that branch
        if branch is None:
            branch = naming.tracked_branch_of(full, self.cfg.git.remote)
        if branch is not None:
            return branch
        if self.cfg.git.push and self.cfg.git.create_pr:
            raise GitError(t("errors.delivery.base_not_branch", base=base))
        return base

    async def deliver(self, ctx: RunContext, title: str, body: str) -> str | None:
        """Push the run branch and open the PR (run branch → user's base branch)."""
        if not self.cfg.git.push:
            return None
        remote = await self.git.remote_url(self.cfg.git.remote)
        if remote is None:
            return None
        if ctx.remote_url is not None and remote != ctx.remote_url:
            raise GitError(f"remote {self.cfg.git.remote!r} changed while the run was in progress "
                           f"({ctx.remote_url} -> {remote}): the branch was not pushed; check .git/config")
        await self.git.push(self.cfg.git.remote, ctx.work_branch)
        if not self.cfg.git.create_pr or self.pr_creator is None:
            return None
        return await self.pr_creator.create(remote, ctx.work_branch, ctx.pr_base or ctx.base_branch, title, body)

    async def release_worktree(self, branch: str) -> None:
        """Remove the worktree of a Worker branch whose result is merged; the branch stays, and a worktree is
        made again when one is needed (``ensure_worktree``).

        Worktrees were removed when a run ended. A run of the third test was in its fourth day then, with a
        worktree for each of its 205 tasks, every one holding a C++ build of its own: 10 GB, on a disk with
        11 GB left and 5 GB a day going. A worktree is a cache of its branch, so a failure here is logged and
        never reaches the caller."""
        try:
            await self.git.remove_worktree(branch)
        except (GitError, OSError) as exc:
            log.warning("the worktree of %s was not removed: %s", branch, exc)

    async def sweep_merged_worktrees(self, run: str, view: RunView) -> int:
        """Remove the worktrees that branches merged by a Leader still have: those a process of an earlier
        version left, or one that stopped between a merge and its clean-up. Returns how many were removed."""
        removed = 0
        try:
            held = await self.git.worktrees()
            merged = {str(e.payload.get("source")) for e in view.of_type(MsgType.MERGE_NOTICE)
                      if is_kind(str(e.sender), KIND_LEADER) and e.payload.get("source")}
            for branch in sorted(merged & set(held)):
                await self.release_worktree(branch)
                removed += 1
            if removed:
                log.info("run %s: removed the worktrees of %d merged worker branch(es)", run, removed)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - housekeeping must not take the runtime down
            log.exception("sweeping the merged worktrees of run %s failed", run)
        return removed

    async def cleanup_run(self, ctx: RunContext) -> None:
        """Remove the run's worker worktrees; unless ``git.keep_branches`` is set, also delete its
        intermediate branches that are already merged into the run branch. Unmerged branches (e.g. of
        a cancelled run) and the run branch itself are always kept."""
        branches = await self._release_run_worktrees(ctx.run)
        if not self.cfg.git.keep_branches:
            for branch in branches:
                if branch != ctx.work_branch and await self.git.is_ancestor(branch, ctx.work_branch):
                    await self.git.delete_branch(branch)

    async def delete_branches(self, run: str) -> list[str]:
        """Remove the run's worktrees and delete every local branch of the run, merged or not: the operator
        deleted the run. Returns the branches that are still there, which git refused to delete."""
        for branch in await self._release_run_worktrees(run):
            await self.git.delete_branch(branch)
        return await self.run_branches(run)

    async def run_branches(self, run: str) -> list[str]:
        """The local branches of ``run``. A run whose id cannot be part of a branch name has none."""
        try:
            prefix = naming.run_prefix(run)
        except ValueError:
            return []
        return await self.git.list_branches(prefix)

    async def _release_run_worktrees(self, run: str) -> list[str]:
        """Remove the worktrees of the run's branches. Returns the branches."""
        branches = await self.run_branches(run)
        await self.git.remove_worktrees(branches)
        await self.git.worktree_run("prune", check=False)
        return branches

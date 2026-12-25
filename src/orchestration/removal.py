"""Deleting what a run left behind, when the operator deletes the run.

``RunRemoval`` deletes, in this order, the run's worktrees and local branches, its trace files and its message
history. The run list is read from the message history, so the history goes last: a deletion that stops
part-way leaves a run that is still listed and can be deleted again. Nothing on the remote is touched: the
pushed branches of the run and its pull request stay.
"""

from __future__ import annotations

from src.agents.executor import AgentExecutor
from src.errors import RunDeletionRefused
from src.explain import explain_read_failure
from src.i18n import t
from src.messaging.base import Messenger
from src.orchestration.delivery import Delivery
from src.orchestration.mirror import LedgerMirror


class RunRemoval:
    """Deletes the worktrees, the local branches, the trace files and the message history of a run."""

    def __init__(self, *, messenger: Messenger, delivery: Delivery, executor: AgentExecutor,
                 mirror: LedgerMirror | None) -> None:
        self.messenger = messenger
        self.delivery = delivery
        self.executor = executor
        self.mirror = mirror

    async def delete(self, run: str) -> None:
        """Delete everything of ``run`` on this machine and its message history. Raises ``RunDeletionRefused``
        at the first thing that cannot be deleted; what comes after it in the order is then untouched."""
        await self.messenger.check_deletable(run)
        await self._delete_branches(run)
        self._delete_trace(run)
        await self.messenger.delete_run(run)

    async def _delete_branches(self, run: str) -> None:
        branches = await self.delivery.run_branches(run)
        left = await self.delivery.delete_branches(run)
        if self.mirror is not None:
            await self.mirror.forget_branches([branch for branch in branches if branch not in left])
        if left:
            raise RunDeletionRefused(t("errors.run.branches_left", branches=", ".join(left)))

    def _delete_trace(self, run: str) -> None:
        trace = self.executor.trace
        if trace is None:
            return
        try:
            trace.delete_run(run)
        except OSError as exc:
            raise RunDeletionRefused(
                t("errors.run.trace_left", path=trace.run_dir(run), reason=explain_read_failure(exc))) from exc

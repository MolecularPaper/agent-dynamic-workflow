"""Per-run context shared by the runtime and the role handlers.

Kept apart from ``runtime.py`` so the handlers (``director``, ``division``, ``department``, ``team``, ``hr``)
can import what they need without importing the ``Runtime`` class that imports them back.
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime

from adw.domain.address import USER
from adw.domain.org import OrgRegistry
from adw.domain.work import RunView

_RUN_ID_PREFIX = "r"
_RUN_ID_TIME = "%Y%m%d-%H%M%S"  # the start time in a run id, in UTC
_RUN_ID_SUFFIX_BYTES = 2  # random bytes behind the time, written as hex


class BudgetPaused(Exception):
    """Raised before an LLM call when the run budget is exhausted; the message stays unacked."""


class RunCancelled(Exception):
    """Raised before an LLM call of a run that was cancelled meanwhile: the handler stops, its message is
    acked and nothing is reported (the cancellation is the user's own doing)."""


@dataclass
class RunContext:
    run: str
    base_branch: str
    work_branch: str
    org: OrgRegistry
    remote_url: str | None = None  # git.remote at start_run; deliver refuses a remote rewritten since
    pr_base: str | None = None  # branch name the PR targets (base_branch resolved by Delivery.pr_base); None = base_branch
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def new_run_id(now: datetime | None = None) -> str:
    """rYYYYMMDD-HHMMSS-xxxx: the timestamp keeps runs sortable and readable, the random hex suffix keeps two
    runs started in the same second (two users, a double click, another process) apart."""
    started = (now or datetime.now(UTC)).strftime(_RUN_ID_TIME)
    return f"{_RUN_ID_PREFIX}{started}-{secrets.token_hex(_RUN_ID_SUFFIX_BYTES)}"


def resume_wait_reason(view: RunView, dispatched: int) -> str | None:
    """Why ``adw resume`` should not wait for the run to finish, or None when waiting makes sense.

    Completion is only signalled by a FINAL_REPORT delivered to this process, so waiting on a run
    that is finished, cancelled, waiting for the user or has nothing to process would never return.
    """
    if view.finished:
        return "the run has already finished"
    if view.cancelled:
        return "the run was cancelled"
    if any(q.to == USER for q in view.open_questions()):
        return "the run is waiting for an answer (use /adw answer)"
    if not dispatched:
        return "no pending messages to process (the run may be stalled; cancel it to release its worktrees)"
    return None

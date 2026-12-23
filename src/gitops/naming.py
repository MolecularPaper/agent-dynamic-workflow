"""Branch naming.

Leaves of integration branches start with ``_`` so that no branch name is a
prefix directory of another one (git stores refs as files; ``a/b`` and ``a/b/c``
cannot coexist):

    adw/<run>/_base                                  Run (the work branch)
    adw/<run>/<dept>.<W>/_dept                       Department
    adw/<run>/<dept>.<W>/<team>/_team                Team
    adw/<run>/<dept>.<W>/<team>/<worker>.<K>         Worker
"""

from __future__ import annotations

import re

from src.domain.work import item_path

HEADS_PREFIX = "refs/heads/"  # the full ref name of a local branch is this followed by the branch name
_REMOTES_PREFIX = "refs/remotes/"  # a remote-tracking branch is this, the remote's name, "/" and the branch name
BRANCH_NAMESPACE = "adw/"  # every branch the runtime creates lives under it
_BASE_LEAF = "_base"
_DEPT_LEAF = "_dept"
_TEAM_LEAF = "_team"
_INTEGRATION_LEAVES = frozenset({_BASE_LEAF, _DEPT_LEAF, _TEAM_LEAF})

_COMPONENT = re.compile(r"^[a-z0-9][a-z0-9.-]*$")


def _check(*components: str) -> None:
    for c in components:
        if not _COMPONENT.match(c) or ".." in c or c.endswith(".lock") or c.endswith("."):
            raise ValueError(f"invalid branch component {c!r}")


def branch_ref(branch: str) -> str:
    """``refs/heads/<branch>``: the full ref name of a local branch."""
    return HEADS_PREFIX + branch


def branch_of(ref: str) -> str | None:
    """The branch a full ref name stands for; None when the ref is not a local branch."""
    return ref[len(HEADS_PREFIX):] if ref.startswith(HEADS_PREFIX) else None


def tracked_branch_of(ref: str, remote: str) -> str | None:
    """The branch of ``remote`` a full ref name tracks; None when the ref is not a remote-tracking branch of it."""
    prefix = f"{_REMOTES_PREFIX}{remote}/"
    return ref[len(prefix):] if ref.startswith(prefix) else None


def run_prefix(run: str) -> str:
    """``adw/<run>/``: every branch of a run lives under it (listing, cleanup, the read-only git tools)."""
    _check(run)
    return f"{BRANCH_NAMESPACE}{run}/"


def base_branch(run: str) -> str:
    return run_prefix(run) + _BASE_LEAF


def is_integration(branch: str) -> bool:
    """True for a branch results are merged into (``_base``, ``_dept``, ``_team``); such a branch is never
    checked out in a worktree."""
    return branch.startswith(BRANCH_NAMESPACE) and branch.rsplit("/", 1)[-1] in _INTEGRATION_LEAVES


def dept_branch(run: str, work_item: str) -> str:
    """``W1/develop`` → ``adw/<run>/develop.W1/_dept``."""
    wo, dept = item_path(work_item)[:2]
    prefix = run_prefix(run)
    _check(dept, wo.lower())
    return f"{prefix}{dept}.{wo.lower()}/{_DEPT_LEAF}"


def team_branch(run: str, work_item: str) -> str:
    _, _, team = item_path(work_item)[:3]
    _check(team)
    return f"{dept_branch(run, work_item).rsplit('/', 1)[0]}/{team}/{_TEAM_LEAF}"


def worker_branch(run: str, work_item: str, worker_id: str) -> str:
    _, _, _, task = item_path(work_item)[:4]
    _check(worker_id, task.lower())
    return f"{team_branch(run, work_item).rsplit('/', 1)[0]}/{worker_id}.{task.lower()}"

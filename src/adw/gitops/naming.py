"""Branch naming.

Leaves of integration branches start with ``_`` so that no branch name is a
prefix directory of another one (git stores refs as files; ``a/b`` and ``a/b/c``
cannot coexist):

    adw/<run>/_base                                  작업용 branch
    adw/<run>/<dept>.<W>/_dept                       Department
    adw/<run>/<dept>.<W>/<team>/_team                Team
    adw/<run>/<dept>.<W>/<team>/<worker>.<K>         Worker
"""

from __future__ import annotations

import re

_COMPONENT = re.compile(r"^[a-z0-9][a-z0-9.-]*$")


def _check(*components: str) -> None:
    for c in components:
        if not _COMPONENT.match(c) or ".." in c or c.endswith(".lock") or c.endswith("."):
            raise ValueError(f"invalid branch component {c!r}")


def run_prefix(run: str) -> str:
    """``adw/<run>/``: every branch of a run lives under it (listing, cleanup, the read-only git tools)."""
    _check(run)
    return f"adw/{run}/"


def base_branch(run: str) -> str:
    return run_prefix(run) + "_base"


def dept_branch(run: str, work_item: str) -> str:
    """``W1/develop`` → ``adw/<run>/develop.W1/_dept``."""
    wo, dept = work_item.split("/")[:2]
    _check(run, dept, wo.lower())
    return f"adw/{run}/{dept}.{wo.lower()}/_dept"


def team_branch(run: str, work_item: str) -> str:
    wo, dept, team = work_item.split("/")[:3]
    _check(team)
    return f"{dept_branch(run, f'{wo}/{dept}').rsplit('/', 1)[0]}/{team}/_team"


def worker_branch(run: str, work_item: str, worker_id: str) -> str:
    wo, dept, team, task = work_item.split("/")[:4]
    _check(worker_id, task.lower())
    return f"{team_branch(run, f'{wo}/{dept}/{team}').rsplit('/', 1)[0]}/{worker_id}.{task.lower()}"

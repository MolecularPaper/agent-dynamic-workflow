"""Messenger addresses: who sends an envelope and who receives it.

An agent of the organization is addressed ``<kind>:<unit>``; the unit is the path of ids from its division or
department down:

    div:<division>                  Division
    mgr:<dept>                      Manager
    pln:<dept>                      Planner
    ldr:<dept>/<team>               Leader
    wkr:<dept>/<team>/<worker>      Worker

The Director, HR and the parties that are not agents have a one-word address each.
"""

from __future__ import annotations

DIRECTOR = "director"
HR = "hr"
USER = "user"  # the operator: questions, answers and the final report
LOG = "log"  # records nobody acts on
RUNTIME = "runtime"  # sender of the records the runtime writes itself

KIND_DIVISION = "div"
KIND_MANAGER = "mgr"
KIND_PLANNER = "pln"
KIND_LEADER = "ldr"
KIND_WORKER = "wkr"

_KIND_SEPARATOR = ":"
_UNIT_SEPARATOR = "/"


def _address(kind: str, *ids: str) -> str:
    return f"{kind}{_KIND_SEPARATOR}{_UNIT_SEPARATOR.join(ids)}"


def division_address(division_id: str) -> str:
    return _address(KIND_DIVISION, division_id)


def manager_address(dept_id: str) -> str:
    return _address(KIND_MANAGER, dept_id)


def planner_address(dept_id: str) -> str:
    return _address(KIND_PLANNER, dept_id)


def leader_address(dept_id: str, team_id: str) -> str:
    return _address(KIND_LEADER, dept_id, team_id)


def worker_address(dept_id: str, team_id: str, worker_id: str) -> str:
    return _address(KIND_WORKER, dept_id, team_id, worker_id)


def team_unit(dept_id: str, team_id: str) -> str:
    """``develop/backend``: the unit of a team, as its Leader's address and a WORKER_PROPOSAL name it."""
    return _UNIT_SEPARATOR.join((dept_id, team_id))


def team_of(unit: str) -> tuple[str, str]:
    """``("develop", "backend")`` for ``develop/backend``. ValueError when the unit does not name a team."""
    dept_id, team_id = unit.split(_UNIT_SEPARATOR)
    return dept_id, team_id


def kind_of(address: str) -> str:
    """``ldr`` for ``ldr:develop/backend``; a one-word address is its own kind."""
    return address.split(_KIND_SEPARATOR, 1)[0]


def is_kind(address: str, kind: str) -> bool:
    """True for an agent address of ``kind`` (a one-word address has no unit and is of no kind here)."""
    return address.startswith(kind + _KIND_SEPARATOR)


def unit_of(address: str) -> str:
    """``develop/backend`` for ``ldr:develop/backend``. IndexError for a one-word address."""
    return address.split(_KIND_SEPARATOR, 1)[1]


def unit_path(address: str) -> list[str]:
    """``["develop", "backend"]`` for ``ldr:develop/backend``. IndexError for a one-word address."""
    return unit_of(address).split(_UNIT_SEPARATOR)

"""Apply HR organization proposals to a registry."""

from __future__ import annotations

from adw.agents.schemas import OrgChange
from adw.domain.org import HR_DIVISION, OrgRegistry

_CREATE_DEPARTMENT = "create_department"  # values of ``OrgChange.action``
_CREATE_DIVISION = "create_division"
_MERGE_DEPARTMENTS = "merge_departments"
# The order the changes of one proposal are applied in.
_APPLY_ORDER = {_CREATE_DEPARTMENT: 0, _CREATE_DIVISION: 1, _MERGE_DEPARTMENTS: 2}


def apply_changes(org: OrgRegistry, changes: list[OrgChange]) -> None:
    # Departments first, then divisions, then merges: a department whose division is only planned in the same
    # proposal is parked in an existing division and listed in the planned division, which then adopts it when
    # it is created (``add_division`` moves the listed departments).
    ordered = sorted(changes, key=lambda c: _APPLY_ORDER[c.action])
    pending_divisions = [c for c in ordered if c.action == _CREATE_DIVISION]
    for change in ordered:
        if change.action == _CREATE_DEPARTMENT:
            division = change.division or ""
            if not org.has_division(division):
                planned = next((d for d in pending_divisions if d.id == division), None)
                if planned is None:
                    raise ValueError(f"division {division!r} does not exist")
                # temporarily create in the first non-HR division; moved when the division is created
                host = next(d.id for d in org.divisions if d.id != HR_DIVISION)
                org.add_department(change.id, change.name, change.specialty, host)
                planned.departments = [*planned.departments, change.id]
            else:
                org.add_department(change.id, change.name, change.specialty, division)
        elif change.action == _CREATE_DIVISION:
            org.add_division(change.id, change.name, change.specialty, change.departments)
        else:
            org.merge_departments(change.sources, change.id, change.name, change.specialty)

"""Apply HR organization proposals to a registry."""

from __future__ import annotations

from adw.agents.schemas import OrgChange
from adw.domain.org import OrgRegistry


def apply_changes(org: OrgRegistry, changes: list[OrgChange]) -> None:
    # Departments first, then divisions, then merges: a department whose division is only planned in the same
    # proposal is parked in an existing division and listed in the planned division, which then adopts it when
    # it is created (``add_division`` moves the listed departments).
    ordered = sorted(changes, key=lambda c: {"create_division": 1, "create_department": 0,
                                             "merge_departments": 2}[c.action])
    pending_divisions = [c for c in ordered if c.action == "create_division"]
    for change in ordered:
        if change.action == "create_department":
            division = change.division or ""
            if not org.has_division(division):
                planned = next((d for d in pending_divisions if d.id == division), None)
                if planned is None:
                    raise ValueError(f"division {division!r} does not exist")
                # temporarily create in the first non-HR division; moved when the division is created
                host = next(d.id for d in org.divisions if d.id != "hr")
                org.add_department(change.id, change.name, change.specialty, host)
                planned.departments = [*planned.departments, change.id]
            else:
                org.add_department(change.id, change.name, change.specialty, division)
        elif change.action == "create_division":
            org.add_division(change.id, change.name, change.specialty, change.departments)
        else:
            org.merge_departments(change.sources, change.id, change.name, change.specialty)

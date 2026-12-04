"""Default organization required by the specification.

HR, Develop, QA, Document and Rule departments must always exist.
"""

from __future__ import annotations

from adw.domain.org import HR_DEPARTMENT, HR_DIVISION, Division, OrgRegistry

DEVELOP_DEPARTMENT = "develop"
_ENGINEERING = "engineering"
_GOVERNANCE = "governance"
# The departments the specification requires, as (id, name, specialty, division).
_DEPARTMENTS = (
    (HR_DEPARTMENT, "HR", "Agent organization documents and agent persona definitions", HR_DIVISION),
    (DEVELOP_DEPARTMENT, "Develop", "Implements features and fixes in the codebase", _ENGINEERING),
    ("qa", "QA", "Writes and runs tests, verifies behaviour, reports defects", _ENGINEERING),
    ("document", "Document", "Writes and maintains project documentation", _GOVERNANCE),
    ("rule", "Rule", "Defines project rules, conventions and contributor guidelines", _GOVERNANCE),
)
REQUIRED_DEPARTMENTS = tuple(dept_id for dept_id, *_ in _DEPARTMENTS)  # an organization change may not remove one


def default_registry() -> OrgRegistry:
    reg = OrgRegistry(
        divisions=[
            Division(id=HR_DIVISION, name="HR",
                     specialty="Organization management: departments, teams, workers, org chart"),
            Division(id=_ENGINEERING, name="Engineering", specialty="Implementation and verification of software"),
            Division(id=_GOVERNANCE, name="Governance", specialty="Project documentation and project rules"),
        ]
    )
    for dept_id, name, specialty, division in _DEPARTMENTS:
        reg.add_department(dept_id, name, specialty, division)
    reg.normalize()
    reg.history.append("seed: default organization")
    return reg

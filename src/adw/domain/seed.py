"""Default organization required by the specification.

HR, Develop, QA, Document and Rule departments must always exist.
"""

from __future__ import annotations

from adw.domain.org import Division, OrgRegistry


def default_registry() -> OrgRegistry:
    reg = OrgRegistry(
        divisions=[
            Division(id="hr", name="HR", specialty="Organization management: departments, teams, workers, org chart"),
            Division(id="engineering", name="Engineering", specialty="Implementation and verification of software"),
            Division(id="governance", name="Governance", specialty="Project documentation and project rules"),
        ]
    )
    reg.add_department("hr", "HR", "Agent organization documents and agent persona definitions", "hr")
    reg.add_department("develop", "Develop", "Implements features and fixes in the codebase", "engineering")
    reg.add_department("qa", "QA", "Writes and runs tests, verifies behaviour, reports defects", "engineering")
    reg.add_department("document", "Document", "Writes and maintains project documentation", "governance")
    reg.add_department("rule", "Rule", "Defines project rules, conventions and contributor guidelines", "governance")
    reg.normalize()
    reg.history.append("seed: default organization")
    return reg

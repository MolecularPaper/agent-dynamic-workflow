"""Scripted 'model' for the end-to-end scenario.

Every decision an LLM would make is scripted by (turn, agent, work_item) so the
test exercises the real runtime, messenger protocol and git flow deterministically.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from src.llm.base import CompletionRequest

CALC_ALICE = "def add(a, b):\n    return a + b\n"
CALC_BOB = "def add(a, b):\n    return a + b  # bob\n\n\ndef sub(a, b):\n    return a - b\n"
CALC_RESOLVED = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"


class Scenario:
    def __init__(self, director_feedback_on_w1: bool = True):
        self.seen: Counter[tuple[str, str]] = Counter()
        self.director_feedback_on_w1 = director_feedback_on_w1
        self.log: list[tuple[str, str, str]] = []

    def __call__(self, request: CompletionRequest, step: int) -> list[tuple[str, dict[str, Any]]] | str:
        meta = request.metadata
        turn, agent, wi = meta["turn"], meta["agent"], meta.get("work_item", "")
        if step == 0:
            self.seen[(turn, wi or agent)] += 1
            self.log.append((turn, agent, wi))
        n = self.seen[(turn, wi or agent)]
        handler = getattr(self, turn)
        return handler(request, step, agent, wi, n)

    @staticmethod
    def submit(**payload: Any) -> list[tuple[str, dict[str, Any]]]:
        return [("submit", payload)]

    # ------------------------------------------------------------------ management
    def director_analyze(self, req, step, agent, wi, n):
        return self.submit(goal="Add a calculator module with tests and docs",
                           acceptance_criteria=["add() works", "tests exist", "docs exist"],
                           required_capabilities=["python", "testing", "documentation", "security review"])

    def hr_assess(self, req, step, agent, wi, n):
        change = {"action": "create_department", "id": "security", "name": "Security",
                  "specialty": "Security review of code changes", "division": "engineering",
                  "rationale": "directive requires a security review" + (" (revised)" if n > 1 else "")}
        return self.submit(sufficient=False, rationale="security capability missing", changes=[change])

    def director_review_org(self, req, step, agent, wi, n):
        if n == 1:
            return self.submit(verdict="FEEDBACK", comments="explain the rationale in more detail")
        return self.submit(verdict="APPROVE", comments="ok")

    def director_dispatch(self, req, step, agent, wi, n):
        if step == 0:  # a malformed id must come back as a correctable tool error
            return self.submit(work_orders=[{"id": "W 1 (calc)", "division": "engineering", "objective": "x",
                                             "depends_on": []}])
        assert "must look like W1" in req.messages[-1].content
        return self.submit(work_orders=[
            {"id": "W1", "division": "engineering", "objective": "Implement calc.py with add/sub and tests",
             "depends_on": []},
            {"id": "W2", "division": "governance", "objective": "Document the calculator", "depends_on": ["W1"]},
        ])

    def director_review(self, req, step, agent, wi, n):
        if wi == "W1" and n == 1 and self.director_feedback_on_w1:
            return self.submit(verdict="FEEDBACK", comments="add a docstring to add()",
                               required_changes=["docstring on add"])
        return self.submit(verdict="APPROVE", comments="looks good")

    def director_final(self, req, step, agent, wi, n):
        return self.submit(title="Add calculator", summary="Calculator implemented, tested and documented.",
                           details="Details", risks=[])

    def division_dispatch(self, req, step, agent, wi, n):
        if agent == "div:engineering":
            return self.submit(orders=[
                {"department": "develop", "objective": "implement calc.py", "depends_on": []},
                {"department": "qa", "objective": "write tests for calc.py", "depends_on": ["develop"]},
            ])
        return self.submit(orders=[{"department": "document", "objective": "write docs/calc.md"}])

    def division_review(self, req, step, agent, wi, n):
        return self.submit(verdict="APPROVE", comments="merged")

    def division_route_feedback(self, req, step, agent, wi, n):
        return self.submit(targets=[{"child": "develop", "instructions": "add a docstring to add()"}])

    def hr_review_team(self, req, step, agent, wi, n):
        return self.submit(verdict="APPROVE", comments="team approved")

    def hr_review_worker(self, req, step, agent, wi, n):
        return self.submit(verdict="APPROVE", comments="worker approved")

    # ------------------------------------------------------------------ department
    def planner_plan(self, req, step, agent, wi, n):
        dept = agent.split(":")[1]
        team = f"{dept}-core"
        return self.submit(summary=f"plan v{n} for {wi}", steps=["do it"], assignments=[{
            "team": team, "objective": f"deliver {wi}",
            "new_team": {"name": f"{dept} core", "specialty": dept, "rationale": "no team yet"},
        }])

    def manager_review_plan(self, req, step, agent, wi, n):
        if agent == "mgr:develop" and n == 1:
            return self.submit(verdict="FEEDBACK", comments="be more specific")
        return self.submit(verdict="APPROVE", comments="plan ok")

    def manager_review_worker(self, req, step, agent, wi, n):
        return self.submit(verdict="APPROVE", comments="needed")

    def manager_review_team(self, req, step, agent, wi, n):
        return self.submit(verdict="APPROVE", comments="team result ok")

    def manager_route_feedback(self, req, step, agent, wi, n):  # pragma: no cover - single team per dept
        return self.submit(targets=[])

    # ------------------------------------------------------------------ team
    def leader_decompose(self, req, step, agent, wi, n):
        dept = agent.split(":")[1].split("/")[0]
        if "Feedback to address" in req.messages[0].content:
            return self.submit(tasks=[{"worker": "alice", "instructions": "add a docstring to add()"}])
        if dept == "develop":
            return self.submit(tasks=[
                {"worker": "alice", "instructions": "create calc.py with add()",
                 "new_worker": {"name": "Alice", "specialty": "python", "persona": "careful python dev",
                                "rationale": "implementation"}},
                {"worker": "bob", "instructions": "create calc.py with sub()",
                 "new_worker": {"name": "Bob", "specialty": "python", "persona": "python dev",
                                "rationale": "parallel implementation"}},
            ])
        worker = f"{dept}-writer"
        return self.submit(tasks=[{"worker": worker, "instructions": f"produce {dept} deliverable",
                                   "new_worker": {"name": worker, "specialty": dept, "persona": dept,
                                                  "rationale": "first worker"}}])

    def leader_review(self, req, step, agent, wi, n):
        if step == 0:
            prompt = req.messages[0].content
            base = prompt.split("view_diff(base='")[1].split("'")[0]
            head = prompt.split("head='")[1].split("'")[0]
            return [("view_diff", {"base": base, "head": head})]
        if wi.endswith("/K1") and "develop" in wi and n == 1:
            return self.submit(verdict="FEEDBACK", comments="use four-space indentation consistently")
        if wi.endswith("/K2") and "develop" in wi and n == 1:
            return self.submit(verdict="REJECT", comments="wrong approach, redo")
        return self.submit(verdict="APPROVE", comments="fine")

    def worker_execute(self, req, step, agent, wi, n):
        if step > 0:
            return self.submit(summary=f"done {wi}", files_changed=["x"], tests_run=[])
        prompt = req.messages[0].content
        worker = agent.split("/")[-1]
        if "Files with merge conflicts" in prompt or "conflict" in prompt.split("## Instructions")[1][:300]:
            return [("write_file", {"path": "calc.py", "content": CALC_RESOLVED})]
        if "docstring" in prompt:
            return [("write_file", {"path": "calc.py",
                                    "content": CALC_RESOLVED.replace("    return a + b",
                                                                     '    """Add."""\n    return a + b', 1)})]
        if worker == "alice":
            return [("write_file", {"path": "calc.py", "content": CALC_ALICE})]
        if worker == "bob":
            return [("write_file", {"path": "calc.py", "content": CALC_BOB})]
        path = {"qa-writer": "tests/test_calc.py", "document-writer": "docs/calc.md",
                "hr-writer": ".adw/org/ORG_CHART.md"}[worker]
        return [("write_file", {"path": path, "content": f"# {worker}\n"})]

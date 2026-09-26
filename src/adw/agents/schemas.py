"""Structured outputs of every agent turn (delivered through the terminal ``submit`` tool)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from adw.domain.envelope import Verdict
from adw.domain.org import ModelRequirement


class DirectorAnalysis(BaseModel):
    goal: str = Field(description="One-paragraph restatement of what the user wants")
    acceptance_criteria: list[str] = Field(default_factory=list)
    required_capabilities: list[str] = Field(default_factory=list,
                                             description="Kinds of expertise needed, e.g. backend, docs, testing")
    questions: list[str] = Field(default_factory=list,
                                 description="Blocking clarification questions for the user; empty if none")
    status_note: str = ""


class OrgChange(BaseModel):
    action: Literal["create_department", "merge_departments", "create_division"]
    id: str = Field(description="Id of the department/division to create, or the merge target department")
    name: str
    specialty: str
    division: str | None = Field(default=None, description="create_department: division that will own it")
    departments: list[str] = Field(default_factory=list, description="create_division: departments to move into it")
    sources: list[str] = Field(default_factory=list, description="merge_departments: departments to merge")
    rationale: str


class OrgAssessment(BaseModel):
    sufficient: bool = Field(description="True when the current organization can carry out the directive")
    rationale: str
    changes: list[OrgChange] = Field(default_factory=list)


class ReviewDecision(BaseModel):
    verdict: Verdict = Field(description="APPROVE, FEEDBACK (revise the same work) or REJECT (discard and redo)")
    comments: str
    required_changes: list[str] = Field(default_factory=list)


class WorkOrderSpec(BaseModel):
    id: str = Field(description="Short id such as W1, W2")
    division: str
    objective: str
    deliverables: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list, description="Ids of work orders that must be approved first")


class DispatchPlan(BaseModel):
    work_orders: list[WorkOrderSpec]
    status_note: str = ""


class DirectorReview(BaseModel):
    verdict: Literal["APPROVE", "FEEDBACK"]
    comments: str
    required_changes: list[str] = Field(default_factory=list)
    follow_up_work_orders: list[WorkOrderSpec] = Field(
        default_factory=list, description="New work orders for other divisions (e.g. fixes for defects QA found)"
    )


class DeptOrderSpec(BaseModel):
    department: str
    objective: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list, description="Department ids that must be merged first")


class DivisionPlan(BaseModel):
    orders: list[DeptOrderSpec]


class NewTeamSpec(BaseModel):
    name: str
    specialty: str
    rationale: str
    leader_requirement: ModelRequirement = Field(default_factory=ModelRequirement)


class TeamAssignment(BaseModel):
    team: str = Field(description="Existing team id, or the id of a new team to create")
    objective: str
    new_team: NewTeamSpec | None = Field(default=None, description="Required when `team` does not exist yet")


class DeptPlan(BaseModel):
    summary: str
    steps: list[str]
    assignments: list[TeamAssignment]
    risks: list[str] = Field(default_factory=list)


class NewWorkerSpec(BaseModel):
    name: str
    specialty: str
    persona: str = Field(description="Instructions that define how this worker behaves")
    rationale: str
    requirement: ModelRequirement = Field(default_factory=lambda: ModelRequirement(domain="code"))


class TaskSpec(BaseModel):
    worker: str = Field(description="Existing worker id, or the id of a new worker to create")
    instructions: str
    new_worker: NewWorkerSpec | None = None


class TeamPlan(BaseModel):
    tasks: list[TaskSpec]


class WorkerResult(BaseModel):
    summary: str
    files_changed: list[str] = Field(default_factory=list)
    tests_run: list[str] = Field(default_factory=list)
    notes: str = ""


class FeedbackTarget(BaseModel):
    child: str = Field(description="Department id (for divisions) or team id (for managers)")
    instructions: str


class FeedbackRouting(BaseModel):
    targets: list[FeedbackTarget]


class RevisedTeamProposal(BaseModel):
    team: str
    spec: NewTeamSpec


class RevisedWorkerProposal(BaseModel):
    worker: str
    spec: NewWorkerSpec


class FinalReport(BaseModel):
    title: str
    summary: str
    details: str
    risks: list[str] = Field(default_factory=list)

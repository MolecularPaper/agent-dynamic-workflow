"""Structured outputs of every agent turn (delivered through the terminal ``submit`` tool)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from src.domain.envelope import Verdict
from src.domain.org import ModelRequirement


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
    add_paths: list[str] = Field(default_factory=list, description=(
        "Only when you send a worker's task back (FEEDBACK or REJECT): files or directories outside the paths of the task that "
        "the worker has to change to do what you ask. The runtime refuses a submission that changes anything "
        "outside the paths of its task; a path listed here is added to them."))


class WorkOrderSpec(BaseModel):
    id: str = Field(description="Short id such as W1, W2")
    division: str
    objective: str
    deliverables: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list, description="Ids of work orders that must be approved first")
    paths: list[str] = Field(default_factory=list, description=(
        "Repository-relative files or directories this part creates or changes (a directory covers everything "
        "under it). Parts of one plan must not share a path unless one depends on the other."))


class DispatchPlan(BaseModel):
    work_orders: list[WorkOrderSpec]
    check_commands: list[str] = Field(default_factory=list, description=(
        "Commands that verify the whole result (the repository's test and lint commands). The runtime runs them "
        "on the run branch when every work order is approved. Each must be a single command a Worker can run; "
        "empty when the repository has no such command."))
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
    paths: list[str] = Field(default_factory=list, description=(
        "Repository-relative files or directories this part creates or changes (a directory covers everything "
        "under it). Parts of one plan must not share a path unless one depends on the other."))


class DivisionPlan(BaseModel):
    orders: list[DeptOrderSpec]
    contracts: str = Field(default="", description=(
        "What the departments share and must agree on before they start: interfaces, data formats, file "
        "layout, names. Quoted to every department."))


class NewTeamSpec(BaseModel):
    name: str
    specialty: str
    rationale: str
    leader_requirement: ModelRequirement = Field(default_factory=ModelRequirement)


class TeamAssignment(BaseModel):
    team: str = Field(description="Existing team id, or the id of a new team to create")
    objective: str
    new_team: NewTeamSpec | None = Field(default=None, description="Required when `team` does not exist yet")
    paths: list[str] = Field(default_factory=list, description=(
        "Repository-relative files or directories this part creates or changes (a directory covers everything "
        "under it). Parts of one plan must not share a path unless one depends on the other."))
    depends_on: list[str] = Field(default_factory=list, description=(
        "Team ids of this plan whose merged result this team needs before it starts"))


class DeptPlan(BaseModel):
    summary: str
    steps: list[str]
    assignments: list[TeamAssignment]
    contracts: str = Field(default="", description=(
        "What the teams share and must agree on before they start: module paths, names and signatures of "
        "classes and functions, data formats. Quoted to every team; required with more than one team."))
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
    paths: list[str] = Field(default_factory=list, description=(
        "Repository-relative files or directories this part creates or changes (a directory covers everything "
        "under it). Parts of one plan must not share a path unless one depends on the other."))
    depends_on: list[int] = Field(default_factory=list, description=(
        "1-based positions of tasks in this plan whose merged result this task needs before it starts"))


class TeamPlan(BaseModel):
    tasks: list[TaskSpec]
    contracts: str = Field(default="", description=(
        "What the tasks share and must agree on: file and module names, names and signatures of classes and "
        "functions, data formats. Quoted to every worker; required with more than one task."))


class ArbitrationDecision(BaseModel):
    decision: Literal["accept", "revise", "redo"] = Field(description=(
        "accept: take the submission as it is (the open issues are recorded). revise: the submitter gets your "
        "instructions as binding feedback and a new set of rounds. redo: discard the work and restart it."))
    instructions: str = Field(description=(
        "revise/redo: the concrete, complete steps that end the disagreement. accept: the open issues you accept"))
    rationale: str = ""
    add_paths: list[str] = Field(default_factory=list, description=(
        "Only when you send a worker's task back (revise or redo): files or directories outside the paths of the task that "
        "the worker has to change to do what you ask. The runtime refuses a submission that changes anything "
        "outside the paths of its task; a path listed here is added to them."))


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

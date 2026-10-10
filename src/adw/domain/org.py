"""Organization registry: Divisions, Departments, Teams and the agents in them.

The registry is persisted as ``.adw/org/registry.yaml`` inside the target
project (committed by the runtime) so the organization evolves with the project.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Literal

import yaml
from pydantic import BaseModel, Field

REGISTRY_PATH = ".adw/org/registry.yaml"
# Files no Worker may change (the file tools refuse them and commit_all restores them): organization changes
# go through HR and the Director, and the configuration (command allow list, sandbox, checks) and the model
# catalog (prices, scores) are the operator's. String literals: config.py must stay importable from here.
RUNTIME_OWNED_PATHS = (REGISTRY_PATH, ".adw/config.yaml", ".adw/models.yaml")
HR_DIVISION = "hr"
HR_DEPARTMENT = "hr"


class Role(StrEnum):
    DIRECTOR = "director"
    HR = "hr"
    DIVISION = "division"
    MANAGER = "manager"
    PLANNER = "planner"
    LEADER = "leader"
    WORKER = "worker"


class Tier(StrEnum):
    MANAGEMENT = "management"
    DEPARTMENT = "department"
    TEAM = "team"


ROLE_TIER: dict[Role, Tier] = {
    Role.DIRECTOR: Tier.MANAGEMENT,
    Role.HR: Tier.MANAGEMENT,
    Role.DIVISION: Tier.MANAGEMENT,
    Role.MANAGER: Tier.DEPARTMENT,
    Role.PLANNER: Tier.DEPARTMENT,
    Role.LEADER: Tier.TEAM,
    Role.WORKER: Tier.TEAM,
}

_SLUG_RE = re.compile(r"[^a-z0-9-]+")


def slugify(value: str) -> str:
    slug = _SLUG_RE.sub("-", value.strip().lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        raise ValueError(f"cannot build an id from {value!r}")
    return slug[:40]


class ModelRequirement(BaseModel):
    domain: Literal["code", "docs", "test", "analysis", "general"] = "general"
    min_context: int = 32_000
    quality: Literal["low", "medium", "high"] = "medium"
    needs_vision: bool = False
    max_output_price: float | None = None  # USD per 1M output tokens


class AgentSpec(BaseModel):
    id: str
    role: Role
    name: str
    persona: str = ""
    model: str | None = None
    requirement: ModelRequirement = Field(default_factory=ModelRequirement)


class Team(BaseModel):
    id: str
    name: str
    specialty: str
    leader: AgentSpec
    workers: list[AgentSpec] = Field(default_factory=list)

    def worker(self, worker_id: str) -> AgentSpec:
        for w in self.workers:
            if w.id == worker_id:
                return w
        raise KeyError(f"worker {worker_id} not in team {self.id}")


class Department(BaseModel):
    id: str
    name: str
    specialty: str
    division: str
    manager: AgentSpec
    planner: AgentSpec
    teams: list[Team] = Field(default_factory=list)

    def team(self, team_id: str) -> Team:
        for t in self.teams:
            if t.id == team_id:
                return t
        raise KeyError(f"team {team_id} not in department {self.id}")

    def has_team(self, team_id: str) -> bool:
        return any(t.id == team_id for t in self.teams)


class Division(BaseModel):
    id: str
    name: str
    specialty: str
    # None when the division has a single department (its manager acts as division)
    # or for the HR division (the HR agent acts as division).
    agent: AgentSpec | None = None


class OrgRegistry(BaseModel):
    version: int = 1
    divisions: list[Division] = Field(default_factory=list)
    departments: list[Department] = Field(default_factory=list)
    history: list[str] = Field(default_factory=list)

    # ----- lookup -----------------------------------------------------------------
    def division(self, division_id: str) -> Division:
        for d in self.divisions:
            if d.id == division_id:
                return d
        raise KeyError(f"unknown division {division_id}")

    def department(self, dept_id: str) -> Department:
        for d in self.departments:
            if d.id == dept_id:
                return d
        raise KeyError(f"unknown department {dept_id}")

    def has_department(self, dept_id: str) -> bool:
        return any(d.id == dept_id for d in self.departments)

    def has_division(self, division_id: str) -> bool:
        return any(d.id == division_id for d in self.divisions)

    def departments_of(self, division_id: str) -> list[Department]:
        return [d for d in self.departments if d.division == division_id]

    def is_single_department_division(self, division_id: str) -> bool:
        return division_id != HR_DIVISION and len(self.departments_of(division_id)) == 1

    def division_head(self, division_id: str) -> str:
        """Messenger address of the agent that plays the Division role."""
        if division_id == HR_DIVISION:
            return "hr"
        depts = self.departments_of(division_id)
        if len(depts) == 1:
            return f"mgr:{depts[0].id}"
        return f"div:{division_id}"

    def all_agents(self) -> list[tuple[str, AgentSpec]]:
        """(address, spec) for every agent defined in the registry."""
        out: list[tuple[str, AgentSpec]] = []
        for div in self.divisions:
            if div.agent is not None:
                out.append((f"div:{div.id}", div.agent))
        for dept in self.departments:
            out.append((f"mgr:{dept.id}", dept.manager))
            out.append((f"pln:{dept.id}", dept.planner))
            for team in dept.teams:
                out.append((f"ldr:{dept.id}/{team.id}", team.leader))
                for w in team.workers:
                    out.append((f"wkr:{dept.id}/{team.id}/{w.id}", w))
        return out

    # ----- mutation ---------------------------------------------------------------
    def normalize(self) -> None:
        """Keep division agents consistent with the single-department rule."""
        for div in self.divisions:
            if div.id == HR_DIVISION or len(self.departments_of(div.id)) <= 1:
                div.agent = None
            elif div.agent is None:
                div.agent = AgentSpec(
                    id=f"{div.id}-division",
                    role=Role.DIVISION,
                    name=f"{div.name} Division",
                    requirement=ModelRequirement(domain="analysis", quality="high"),
                )

    def add_department(self, dept_id: str, name: str, specialty: str, division: str) -> Department:
        dept_id = slugify(dept_id)
        if self.has_department(dept_id):
            raise ValueError(f"department {dept_id} already exists")
        if not self.has_division(division):
            raise ValueError(f"division {division} does not exist")
        dept = Department(
            id=dept_id,
            name=name,
            specialty=specialty,
            division=division,
            manager=AgentSpec(
                id=f"{dept_id}-manager",
                role=Role.MANAGER,
                name=f"{name} Manager",
                requirement=ModelRequirement(domain="analysis", quality="high"),
            ),
            planner=AgentSpec(
                id=f"{dept_id}-planner",
                role=Role.PLANNER,
                name=f"{name} Planner",
                requirement=ModelRequirement(domain="analysis", quality="medium"),
            ),
        )
        self.departments.append(dept)
        self.normalize()
        return dept

    def add_division(self, division_id: str, name: str, specialty: str, departments: list[str]) -> Division:
        division_id = slugify(division_id)
        if self.has_division(division_id):
            raise ValueError(f"division {division_id} already exists")
        div = Division(id=division_id, name=name, specialty=specialty)
        self.divisions.append(div)
        for dept_id in departments:
            dept = self.department(dept_id)
            if dept.division == HR_DIVISION:
                raise ValueError("HR departments cannot leave the HR division")
            dept.division = division_id
        self._drop_empty_divisions()
        self.normalize()
        return div

    def merge_departments(self, sources: list[str], target: str, name: str, specialty: str) -> Department:
        """Merge ``sources`` into ``target`` (created when missing, in the first source's division)."""
        if not sources:
            raise ValueError("merge needs at least one source department")
        first = self.department(sources[0])
        target = slugify(target)
        if not self.has_department(target):
            self.add_department(target, name, specialty, first.division)
        tgt = self.department(target)
        tgt.name, tgt.specialty = name, specialty
        for src_id in sources:
            if src_id == target:
                continue
            src = self.department(src_id)
            for team in src.teams:
                if tgt.has_team(team.id):  # keep team ids unique: they are addresses and branch names
                    candidate, n = f"{team.id}-{src.id}", 2
                    while tgt.has_team(candidate):
                        candidate, n = f"{team.id}-{src.id}-{n}", n + 1
                    team.id = candidate
                tgt.teams.append(team)
            self.departments.remove(src)
        self._drop_empty_divisions()
        self.normalize()
        return tgt

    def add_team(self, dept_id: str, team_id: str, name: str, specialty: str,
                 leader_requirement: ModelRequirement | None = None) -> Team:
        dept = self.department(dept_id)
        team_id = slugify(team_id)
        if dept.has_team(team_id):
            raise ValueError(f"team {team_id} already exists in {dept_id}")
        team = Team(
            id=team_id,
            name=name,
            specialty=specialty,
            leader=AgentSpec(
                id=f"{team_id}-leader",
                role=Role.LEADER,
                name=f"{name} Leader",
                requirement=leader_requirement or ModelRequirement(domain="analysis"),
            ),
        )
        dept.teams.append(team)
        return team

    def add_worker(self, dept_id: str, team_id: str, worker_id: str, name: str, persona: str,
                   requirement: ModelRequirement | None = None) -> AgentSpec:
        team = self.department(dept_id).team(team_id)
        worker_id = slugify(worker_id)
        if any(w.id == worker_id for w in team.workers):
            raise ValueError(f"worker {worker_id} already exists in {dept_id}/{team_id}")
        spec = AgentSpec(id=worker_id, role=Role.WORKER, name=name, persona=persona,
                         requirement=requirement or ModelRequirement(domain="code"))
        team.workers.append(spec)
        return spec

    def _drop_empty_divisions(self) -> None:
        self.divisions = [
            d for d in self.divisions if d.id == HR_DIVISION or self.departments_of(d.id)
        ]

    # ----- serialization ----------------------------------------------------------
    def to_yaml(self) -> str:
        return yaml.safe_dump(self.model_dump(mode="json"), sort_keys=False, allow_unicode=True)

    @classmethod
    def from_yaml(cls, text: str) -> OrgRegistry:
        return cls.model_validate(yaml.safe_load(text) or {})

    def summary(self) -> str:
        """Compact textual org chart for prompts."""
        lines: list[str] = []
        for div in self.divisions:
            lines.append(f"- Division `{div.id}` ({div.name}): {div.specialty} [head: {self.division_head(div.id)}]")
            for dept in self.departments_of(div.id):
                lines.append(f"  - Department `{dept.id}` ({dept.name}): {dept.specialty}")
                for team in dept.teams:
                    workers = ", ".join(f"{w.id}({w.model or '?'})" for w in team.workers) or "none"
                    lines.append(f"    - Team `{team.id}` ({team.name}): {team.specialty}; workers: {workers}")
        return "\n".join(lines)

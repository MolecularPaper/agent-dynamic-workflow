"""The organization a run works with: built from the run branch, changed atomically, read by address.

``OrgOperations`` builds the ``RunContext`` of a run (run branch, registry, model assignment), applies an approved
organization change (validated on a copy and committed before it becomes visible) and resolves an agent address
to the ``AgentSpec`` the organization holds for it.
"""

from __future__ import annotations

import copy

from src.clock import utc_now
from src.config import AdwConfig
from src.domain.address import (
    DIRECTOR,
    HR,
    KIND_DIVISION,
    KIND_LEADER,
    KIND_MANAGER,
    KIND_PLANNER,
    KIND_WORKER,
    kind_of,
    unit_path,
)
from src.domain.org import REGISTRY_PATH, AgentSpec, OrgRegistry, Role
from src.domain.seed import REQUIRED_DEPARTMENTS, default_registry
from src.domain.work import RunView
from src.gitops import naming
from src.gitops.service import GitService
from src.llm.router import ModelRouter
from src.orchestration.context import RunContext

_COMMIT_PREFIX = "chore(adw): "  # subject prefix of the registry commits the runtime makes
_DIRECTOR_NAME = "Director"  # display names of the two agents that are not in the registry
_HR_NAME = "HR"


class OrgOperations:
    """Builds, changes and reads the organization registry of a run on its run branch."""

    def __init__(self, *, config: AdwConfig, git: GitService, router: ModelRouter) -> None:
        self.cfg = config
        self.git = git
        self.router = router

    async def build_context(self, run: str, view: RunView) -> RunContext:
        """The context of ``run`` from its DIRECTIVE (``view``): the run branch is created, the registry is read
        from it (or seeded) and the agents get their models; a new or changed registry is committed."""
        directive = view.directive
        if directive is None:
            raise RuntimeError(f"run {run} has no DIRECTIVE")
        base = str(directive.payload["base_branch"])
        work_branch = naming.base_branch(run)
        await self.git.create_branch(work_branch, base)
        text = await self.git.read_file(work_branch, REGISTRY_PATH)
        org = OrgRegistry.from_yaml(text) if text else default_registry()
        org.normalize()
        changes = self.router.assign(org)
        ctx = RunContext(run=run, base_branch=base, work_branch=work_branch, org=org,
                         remote_url=directive.payload.get("remote_url"), pr_base=directive.payload.get("pr_base"))
        if text is None or changes:
            note = "initialize organization registry" if text is None else "assign agent models"
            await self.commit_registry(work_branch, org, f"{_COMMIT_PREFIX}{note}")
        return ctx

    async def commit_registry(self, work_branch: str, org: OrgRegistry, message: str) -> str:
        return await self.git.commit_file(work_branch, REGISTRY_PATH, org.to_yaml(), message)

    async def apply_org(self, ctx: RunContext, mutate, note: str) -> OrgRegistry:
        """Apply an approved organization change atomically (validated on a copy)."""
        async with ctx.lock:
            candidate = copy.deepcopy(ctx.org)
            mutate(candidate)
            candidate.normalize()
            missing = [d for d in REQUIRED_DEPARTMENTS if not candidate.has_department(d)]
            if missing:
                raise ValueError(f"required departments would be removed: {missing}")
            self.router.assign(candidate)
            problems = self.router.validate_hierarchy(candidate)
            if problems:
                raise ValueError("model hierarchy violated: " + "; ".join(problems))
            candidate.history.append(f"{utc_now()} {ctx.run}: {note}")
            # Commit first: a failed commit leaves the in-memory organization equal to the committed one, so a
            # retry of the same message (it stays unacked) starts from a consistent state.
            await self.commit_registry(ctx.work_branch, candidate, f"{_COMMIT_PREFIX}{note}")
            ctx.org = candidate
            return candidate

    def spec_for(self, ctx: RunContext, address: str) -> AgentSpec:
        """The agent behind ``address``: the Director and HR are not in the registry and run on the Management
        model; every other agent is read from the organization of ``ctx``."""
        mgmt = self.cfg.models.management_model
        if address == DIRECTOR:
            return AgentSpec(id=DIRECTOR, role=Role.DIRECTOR, name=_DIRECTOR_NAME, model=mgmt)
        if address == HR:
            return AgentSpec(id=HR, role=Role.HR, name=_HR_NAME, model=mgmt)
        kind, parts = kind_of(address), unit_path(address)
        org = ctx.org
        if kind == KIND_DIVISION:
            agent = org.division(parts[0]).agent
            if agent is None:
                raise KeyError(f"division {parts[0]} has no division agent")
            return agent
        dept = org.department(parts[0])
        if kind == KIND_MANAGER:
            return dept.manager
        if kind == KIND_PLANNER:
            return dept.planner
        team = dept.team(parts[1])
        if kind == KIND_LEADER:
            return team.leader
        if kind == KIND_WORKER:
            return team.worker(parts[2])
        raise KeyError(address)

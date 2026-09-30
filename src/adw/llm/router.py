"""Model selection for Department/Team agents and hierarchy enforcement.

Rules:
- Management roles (Director, HR, Division, and a Manager acting as Division) always run on the
  configured Claude management model.
- Department agents must score below every Management model in use.
- Team agents must score below their Department Manager's model (the department head).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from adw.domain.org import ModelRequirement, OrgRegistry
from adw.errors import SetupError
from adw.llm.catalog import ModelCatalog, ModelInfo

CLAUDE_KINDS = frozenset({"anthropic", "claude_code"})
QUALITY_FLOOR = {"low": 0.0, "medium": 60.0, "high": 75.0}


class NoEligibleModel(ValueError):
    pass


@dataclass
class Selection:
    model: str
    candidates: list[str]  # ordered fallback chain, first == model


class ModelRouter:
    def __init__(self, catalog: ModelCatalog, available_providers: set[str], management_model: str,
                 strategy: str = "balanced", provider_kinds: Mapping[str, str] | None = None):
        """``provider_kinds`` maps a provider name to its configured ``kind``; the Management model must belong
        to a Claude provider (kind ``anthropic`` or ``claude_code``). Without the mapping the provider *name*
        ``anthropic`` is trusted, which is what the packaged catalog and tests use."""
        self.catalog = catalog
        self.available = available_providers
        self.management_model = management_model
        self.strategy = strategy
        try:
            info = catalog.get(management_model)
        except KeyError as exc:
            raise SetupError(f"models.management_model: {exc.args[0]}") from exc
        kind = provider_kinds.get(info.provider) if provider_kinds is not None else (
            "anthropic" if info.provider == "anthropic" else None)
        if kind not in CLAUDE_KINDS and "fake" not in available_providers:
            raise SetupError(f"models.management_model: {management_model} is served by provider {info.provider!r} "
                             f"(kind {kind or 'unknown'}), not by Claude; the Management agents run on Claude only "
                             "(a provider of kind anthropic or claude_code)")
        if info.performance_score is None:
            raise SetupError(f"models.management_model: {management_model} has no performance_score in the catalog "
                             "(set it in .adw/models.yaml); the score bounds the models of the lower tiers")

    # ------------------------------------------------------------------ selection
    def eligible(self, req: ModelRequirement, ceiling: float) -> list[ModelInfo]:
        out = []
        for m in self.catalog.all():
            if m.performance_score is None or m.provider not in self.available or not m.tool_calling:
                continue
            if m.performance_score >= ceiling:
                continue
            if m.context < req.min_context or (req.needs_vision and not m.vision):
                continue
            if req.domain not in m.domains and "general" not in m.domains:
                continue
            if req.max_output_price is not None and m.price_out > req.max_output_price:
                continue
            out.append(m)
        return out

    def _rank(self, models: list[ModelInfo], req: ModelRequirement) -> list[ModelInfo]:
        floor = QUALITY_FLOOR[req.quality]
        good = [m for m in models if (m.performance_score or 0) >= floor] or models
        if self.strategy == "quality_first":
            return sorted(good, key=lambda m: (-(m.performance_score or 0), m.price_out))
        if self.strategy == "cost_efficient":
            return sorted(good, key=lambda m: (m.price_in + m.price_out, -(m.performance_score or 0)))
        # balanced: score per blended dollar, but prefer quality for "high"
        weight = 2.0 if req.quality == "high" else 1.0
        return sorted(good, key=lambda m: -((m.performance_score or 0) ** weight) / (1 + m.price_in + m.price_out))

    def select(self, req: ModelRequirement, ceiling: float) -> Selection:
        ranked = self._rank(self.eligible(req, ceiling), req)
        if not ranked:
            raise NoEligibleModel(f"no available model below score {ceiling} satisfies {req.model_dump()}")
        chain = [m.id for m in ranked[:3]]
        return Selection(model=chain[0], candidates=chain)

    # ------------------------------------------------------------------ org level
    def assign(self, org: OrgRegistry) -> list[str]:
        """Assign models to every agent lacking one (or violating the hierarchy). Returns change log."""
        changes: list[str] = []
        mgmt_score = self.catalog.score(self.management_model)
        for div in org.divisions:
            if div.agent is not None and div.agent.model != self.management_model:
                div.agent.model = self.management_model
                changes.append(f"div:{div.id} -> {self.management_model}")
        for dept in org.departments:
            acting_division = org.is_single_department_division(dept.division)
            if acting_division:
                if dept.manager.model != self.management_model:
                    dept.manager.model = self.management_model
                    changes.append(f"mgr:{dept.id} -> {self.management_model} (acts as division)")
            elif not self._valid(dept.manager.model, mgmt_score):
                dept.manager.model = self.select(dept.manager.requirement, mgmt_score).model
                changes.append(f"mgr:{dept.id} -> {dept.manager.model}")
            if not self._valid(dept.planner.model, mgmt_score):
                dept.planner.model = self.select(dept.planner.requirement, mgmt_score).model
                changes.append(f"pln:{dept.id} -> {dept.planner.model}")
            # Team agents must rank below the department head (its Manager).
            dept_ceiling = mgmt_score if acting_division else self.catalog.score(dept.manager.model or "")
            for team in dept.teams:
                for addr, spec in [(f"ldr:{dept.id}/{team.id}", team.leader)] + [
                    (f"wkr:{dept.id}/{team.id}/{w.id}", w) for w in team.workers
                ]:
                    if not self._valid(spec.model, dept_ceiling):
                        spec.model = self.select(spec.requirement, dept_ceiling).model
                        changes.append(f"{addr} -> {spec.model}")
        return changes

    def _valid(self, model: str | None, ceiling: float) -> bool:
        if not model or not self.catalog.has(model):
            return False
        info = self.catalog.get(model)
        return info.provider in self.available and (info.performance_score or 0) < ceiling

    def validate_hierarchy(self, org: OrgRegistry) -> list[str]:
        """Human readable violations (empty list == valid). An agent without a model, or with a model no longer
        in the catalog (an edited ``.adw/models.yaml``), is a violation too, never an exception."""
        problems: list[str] = []
        mgmt = self.catalog.score(self.management_model)

        def score(addr: str, model: str | None) -> float | None:
            """The agent's score, or None (no "below" check possible) after recording why."""
            if not model:
                problems.append(f"{addr} has no model assigned")
            elif not self.catalog.has(model):
                problems.append(f"{addr} model {model} is not in the catalog")
            else:
                return self.catalog.score(model)
            return None

        def not_below(value: float | None, ceiling: float | None) -> bool:
            return value is not None and ceiling is not None and value >= ceiling

        for dept in org.departments:
            acting = org.is_single_department_division(dept.division)
            mgr_score = score(f"{dept.id} manager", dept.manager.model)
            if acting and dept.manager.model != self.management_model:
                problems.append(f"{dept.id} manager acts as division but is not the management model")
            if not acting and not_below(mgr_score, mgmt):
                problems.append(f"{dept.id} manager {dept.manager.model} is not below management")
            if not_below(score(f"{dept.id} planner", dept.planner.model), mgmt):
                problems.append(f"{dept.id} planner is not below management")
            ceiling = mgmt if acting else mgr_score
            for team in dept.teams:
                for spec in [team.leader, *team.workers]:
                    if not_below(score(f"{dept.id}/{team.id}/{spec.id}", spec.model), ceiling):
                        problems.append(f"{dept.id}/{team.id}/{spec.id} {spec.model} is not below its department")
        return problems

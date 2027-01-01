"""Model selection for Department/Team agents and hierarchy enforcement.

Rules:
- Management roles (Director, HR, Division, and a Manager acting as Division) always run on the
  configured Claude management model.
- Department agents must score below every Management model in use.
- Team agents must score below their Department Manager's model (the department head).
- These limits compare the overall score (``performance_score``). Among the models a limit leaves, the score
  of the required domain's area ranks the candidates where the catalog has one (``_ranking_scores``).
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass

from src.domain.address import (
    division_address,
    leader_address,
    manager_address,
    planner_address,
    worker_address,
)
from src.domain.org import Department, ModelRequirement, OrgRegistry
from src.errors import SetupError
from src.i18n import t
from src.llm.base import ANTHROPIC_PROVIDER, KIND_ANTHROPIC, KIND_CLAUDE_CODE
from src.llm.catalog import GENERAL_DOMAIN, ModelCatalog, ModelInfo
from src.llm.fake_provider import FAKE_PROVIDER
from src.problems import MANAGEMENT_MODEL_INVALID

_CLAUDE_KINDS = frozenset({KIND_ANTHROPIC, KIND_CLAUDE_CODE})
_QUALITY_FLOOR = {"low": 0.0, "medium": 60.0, "high": 75.0}
# Exponent of the score in the balanced ranking, by required quality (1.0 where none is listed): "high" weighs
# the score more than the price.
_BALANCED_EXPONENT = {"high": 2.0}
_CHAIN_LENGTH = 3  # models a selection keeps: the chosen one and its fallbacks
_PROVIDER_BLOCK = "provider:"  # prefix of the ``blocked`` key that takes a whole provider out of the routing


class NoEligibleModel(ValueError):
    pass


def _ranking_scores(models: list[ModelInfo], domain: str) -> dict[str, float]:
    """The score, by model id, that ranks each of ``models`` for work of ``domain`` (``ModelInfo.score_for``).
    A model that is rated in the area of another domain but not in that of this one falls back on its overall
    score, which is on another scale. It is held at the area score of every model that scores at least as high
    overall, so a value the catalog lacks does not put it ahead of a model that is rated higher. A model that is
    rated in no such area keeps its overall score, the operator's rating for every domain; the scores of the
    areas that are only shown (``ModelInfo.rated_by_area``) do not change that."""
    rated = [(m.performance_score or 0.0, score) for m in models if (score := m.area_score(domain)) is not None]
    scores = {}
    for m in models:
        own = m.score_for(domain)
        if m.rated_by_area and m.area_score(domain) is None:
            own = min([own, *(score for overall, score in rated if overall >= own)])
        scores[m.id] = own
    return scores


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
        # Models (by id) and whole providers ("provider:<name>") taken out of the routing until an epoch time
        # (math.inf: until the process restarts): a spent quota, rejected credentials, a model the account
        # may not use. Selection skips them; `reassign_blocked` moves the agents that sit on one.
        self.blocked: dict[str, float] = {}
        def kind_of(provider: str) -> str | None:
            if provider_kinds is not None:
                return provider_kinds.get(provider)
            return KIND_ANTHROPIC if provider == ANTHROPIC_PROVIDER else None

        # the models the setting accepts, named in the message so the operator can pick one
        choices = ", ".join(m.id for m in catalog.all()
                            if kind_of(m.provider) in _CLAUDE_KINDS and m.performance_score is not None)
        pick = t("errors.models.pick_one", choices=choices) if choices else t("errors.models.no_claude_models")
        try:
            info = catalog.get(management_model)
        except KeyError as exc:
            raise SetupError(t("errors.models.management_missing", model=management_model, pick=pick),
                             problem=MANAGEMENT_MODEL_INVALID) from exc
        kind = kind_of(info.provider)
        if kind not in _CLAUDE_KINDS and FAKE_PROVIDER not in available_providers:
            raise SetupError(t("errors.models.management_not_claude", model=management_model, provider=info.provider,
                               kind=kind or t("errors.models.unknown_kind"), pick=pick),
                             problem=MANAGEMENT_MODEL_INVALID)
        if info.performance_score is None:
            raise SetupError(t("errors.models.management_no_score", model=management_model),
                             problem=MANAGEMENT_MODEL_INVALID)

    # ------------------------------------------------------------------ blocks
    def block(self, *, model: str | None = None, provider: str | None = None, until: float = math.inf) -> None:
        """Take ``model`` or every model of ``provider`` out of the routing until ``until`` (epoch seconds)."""
        key = model if model is not None else f"{_PROVIDER_BLOCK}{provider}"
        self.blocked[key] = max(self.blocked.get(key, 0.0), until)

    def blocked_until(self, model: str) -> float | None:
        """Until when ``model`` is out of the routing (its own block or its provider's); None when it is usable.
        Expired blocks are dropped."""
        now = time.time()
        for key in [k for k, until in self.blocked.items() if until <= now]:
            del self.blocked[key]
        of_provider = [f"{_PROVIDER_BLOCK}{self.catalog.get(model).provider}"] if self.catalog.has(model) else []
        keys = [model, *of_provider]
        found = [self.blocked[k] for k in keys if k in self.blocked]
        return max(found) if found else None

    def usable(self, model: str | None) -> bool:
        return bool(model) and self.catalog.has(model) and self.catalog.get(model).provider in self.available \
            and self.blocked_until(model) is None

    def reassign_blocked(self, org: OrgRegistry) -> list[str]:
        """Move every Department and Team agent whose model is blocked to the best usable model of its tier.
        An agent with no usable alternative stays where it is (it waits for its provider), and so do the
        Management agents, which run on the management model only. Returns the change log."""
        changes: list[str] = []
        mgmt_score = self.catalog.score(self.management_model)

        def move(addr: str, spec, ceiling: float, above: float | None = None) -> None:
            if self.usable(spec.model) or not spec.model:
                return
            try:
                chosen = self.select(spec.requirement, ceiling, above=above, usable_only=True).model
            except NoEligibleModel:
                return
            changes.append(f"{addr}: {spec.model} -> {chosen}")
            spec.model = chosen

        for dept in org.departments:
            acting = org.is_single_department_division(dept.division)
            if not acting:
                # the new Manager model must still rank above every agent of its teams
                scores = [self.catalog.score(a.model) for team in dept.teams for a in [team.leader, *team.workers]
                          if a.model and self.catalog.has(a.model)]
                move(manager_address(dept.id), dept.manager, mgmt_score, above=max(scores) if scores else None)
            move(planner_address(dept.id), dept.planner, mgmt_score)
            ceiling = self._team_ceiling(dept, acting)  # read after the Manager may have moved
            for team in dept.teams:
                move(leader_address(dept.id, team.id), team.leader, ceiling)
                for w in team.workers:
                    move(worker_address(dept.id, team.id, w.id), w, ceiling)
        return changes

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
            if req.domain not in m.domains and GENERAL_DOMAIN not in m.domains:
                continue
            if req.max_output_price is not None and m.price_out > req.max_output_price:
                continue
            out.append(m)
        return out

    def _rank(self, models: list[ModelInfo], req: ModelRequirement) -> list[ModelInfo]:
        """``models`` in the order of preference for ``req``. They are compared by the score of the required
        domain (``_ranking_scores``); which of them may serve the tier was settled by the overall score."""
        scores = _ranking_scores(models, req.domain)

        def score(m: ModelInfo) -> float:
            return scores[m.id]

        floor = _QUALITY_FLOOR[req.quality]
        good = [m for m in models if score(m) >= floor] or models
        if self.strategy == "quality_first":
            return sorted(good, key=lambda m: (-score(m), m.price_out))
        if self.strategy == "cost_efficient":
            return sorted(good, key=lambda m: (m.price_in + m.price_out, -score(m)))
        # balanced: score per blended dollar, but prefer quality for "high"
        weight = _BALANCED_EXPONENT.get(req.quality, 1.0)
        return sorted(good, key=lambda m: -(score(m) ** weight) / (1 + m.price_in + m.price_out))

    def select(self, req: ModelRequirement, ceiling: float, *, above: float | None = None,
               usable_only: bool = False) -> Selection:
        """The best model for ``req`` scoring below ``ceiling`` (and above ``above`` when given). Blocked models
        are passed over while a usable one exists; with ``usable_only`` they are never chosen."""
        pool = [m for m in self.eligible(req, ceiling) if above is None or (m.performance_score or 0) > above]
        usable = [m for m in pool if self.blocked_until(m.id) is None]
        ranked = self._rank(usable or ([] if usable_only else pool), req)
        if not ranked:
            raise NoEligibleModel(f"no available model below score {ceiling} satisfies {req.model_dump()}")
        chain = [m.id for m in ranked[:_CHAIN_LENGTH]]
        return Selection(model=chain[0], candidates=chain)

    # ------------------------------------------------------------------ org level
    def assign(self, org: OrgRegistry) -> list[str]:
        """Assign models to every agent lacking one (or violating the hierarchy). Returns change log."""
        changes: list[str] = []
        mgmt_score = self.catalog.score(self.management_model)
        for div in org.divisions:
            if div.agent is not None and div.agent.model != self.management_model:
                div.agent.model = self.management_model
                changes.append(f"{division_address(div.id)} -> {self.management_model}")
        for dept in org.departments:
            acting_division = org.is_single_department_division(dept.division)
            if acting_division:
                if dept.manager.model != self.management_model:
                    dept.manager.model = self.management_model
                    changes.append(f"{manager_address(dept.id)} -> {self.management_model} (acts as division)")
            elif not self._valid(dept.manager.model, mgmt_score):
                dept.manager.model = self.select(dept.manager.requirement, mgmt_score).model
                changes.append(f"{manager_address(dept.id)} -> {dept.manager.model}")
            if not self._valid(dept.planner.model, mgmt_score):
                dept.planner.model = self.select(dept.planner.requirement, mgmt_score).model
                changes.append(f"{planner_address(dept.id)} -> {dept.planner.model}")
            dept_ceiling = self._team_ceiling(dept, acting_division)
            for team in dept.teams:
                for addr, spec in [(leader_address(dept.id, team.id), team.leader)] + [
                    (worker_address(dept.id, team.id, w.id), w) for w in team.workers
                ]:
                    if not self._valid(spec.model, dept_ceiling):
                        spec.model = self.select(spec.requirement, dept_ceiling).model
                        changes.append(f"{addr} -> {spec.model}")
        return changes

    def _team_ceiling(self, dept: Department, acting: bool) -> float:
        """The score every Team agent of ``dept`` must stay below: that of its Manager's model. The management
        model bounds the teams instead when the Manager acts as the Division (it runs on that model), and when
        the Manager has no model or one that has left the catalog (there is no score to compare against)."""
        model = dept.manager.model
        if acting or not model or not self.catalog.has(model):
            return self.catalog.score(self.management_model)
        return self.catalog.score(model)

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

from __future__ import annotations

import pytest

from src.agents.schemas import OrgChange
from src.domain.org import ModelRequirement, OrgRegistry
from src.domain.seed import DEVELOP_DEPARTMENT, REQUIRED_DEPARTMENTS, default_registry
from src.errors import SetupError
from src.llm.catalog import ModelCatalog, ModelInfo
from src.llm.router import ModelRouter, NoEligibleModel
from src.orchestration.dag import ready, validate_dag
from src.orchestration.orgchanges import apply_changes


def catalog() -> ModelCatalog:
    return ModelCatalog.load()


def test_default_org_has_required_departments_and_heads():
    org = default_registry()
    assert {d.id for d in org.departments} == {"hr", "develop", "qa", "document", "rule"}
    assert REQUIRED_DEPARTMENTS == ("hr", "develop", "qa", "document", "rule") and DEVELOP_DEPARTMENT == "develop"
    assert all(org.has_department(dept) for dept in REQUIRED_DEPARTMENTS)
    assert org.division_head("hr") == "hr"
    assert org.division_head("engineering") == "div:engineering"
    assert org.division("engineering").agent is not None


def test_single_department_division_is_led_by_manager():
    org = default_registry()
    org.add_division("platform", "Platform", "infra", ["develop"])
    assert org.division_head("platform") == "mgr:develop"
    assert org.division("platform").agent is None
    # engineering keeps only QA → its manager now acts as division
    assert org.division_head("engineering") == "mgr:qa"


def test_merge_departments_moves_teams_and_drops_sources():
    org = default_registry()
    org.add_department("frontend", "Frontend", "ui", "engineering")
    org.add_team("frontend", "web", "Web", "react")
    org.merge_departments(["frontend"], "develop", "Develop", "all code")
    assert not org.has_department("frontend")
    assert org.department("develop").has_team("web")


def test_registry_yaml_roundtrip():
    org = default_registry()
    org.add_team("develop", "core", "Core", "python")
    assert OrgRegistry.from_yaml(org.to_yaml()) == org


def test_apply_changes_creates_division_with_new_department():
    org = default_registry()
    apply_changes(org, [
        OrgChange(action="create_department", id="security", name="Security", specialty="sec",
                  division="trust", rationale="r"),
        OrgChange(action="create_division", id="trust", name="Trust", specialty="safety", rationale="r"),
    ])
    assert org.department("security").division == "trust"
    assert org.division_head("trust") == "mgr:security"


def test_router_enforces_hierarchy_with_anthropic_only():
    router = ModelRouter(catalog(), {"anthropic"}, "claude-opus-5")
    org = default_registry()
    org.add_team("develop", "core", "Core", "python")
    org.add_worker("develop", "core", "alice", "Alice", "dev")
    router.assign(org)
    assert router.validate_hierarchy(org) == []
    mgmt = router.catalog.score("claude-opus-5")
    dev = org.department("develop")
    assert router.catalog.score(dev.manager.model) < mgmt
    assert router.catalog.score(dev.team("core").workers[0].model) < router.catalog.score(dev.manager.model)
    # the HR department is alone in the HR division but HR (not its manager) is the division head
    assert org.department("hr").manager.model != "claude-opus-5"


def test_router_acting_division_manager_uses_management_model():
    router = ModelRouter(catalog(), {"anthropic"}, "claude-opus-5")
    org = default_registry()
    org.add_division("platform", "Platform", "infra", ["develop"])
    router.assign(org)
    assert org.department("develop").manager.model == "claude-opus-5"


def test_router_rejects_non_claude_management_model():
    cat = catalog()
    cat.add(ModelInfo(id="other", provider="openai", performance_score=99))
    with pytest.raises(SetupError, match="Claude 모델이 아닙니다"):
        ModelRouter(cat, {"anthropic", "openai"}, "other")
    with pytest.raises(SetupError, match="모델 목록에 없습니다") as unknown:
        ModelRouter(cat, {"anthropic"}, "claude-typo")
    # the message names what can be entered instead: the scored models of the Claude providers, and no other
    claude = ", ".join(m.id for m in cat.all() if m.provider == "anthropic" and m.performance_score is not None)
    assert claude and f"다음 가운데 하나를 적으세요: {claude}." in str(unknown.value)


def test_router_checks_the_provider_kind_not_its_name():
    """A provider *named* anthropic but configured as an OpenAI-compatible endpoint is not Claude: the
    Management tier must not silently run on another vendor because of a provider name."""
    cat = catalog()
    with pytest.raises(SetupError, match="종류 openai_compat"):
        ModelRouter(cat, {"anthropic"}, "claude-opus-5", provider_kinds={"anthropic": "openai_compat"})
    # the Claude Code login is Claude too, whatever the provider is called
    cat.add(ModelInfo(id="claude-via-cli", provider="cli", performance_score=95))
    ModelRouter(cat, {"cli"}, "claude-via-cli", provider_kinds={"cli": "claude_code"})
    # without the mapping the packaged provider name is trusted (the default catalog, most tests)
    ModelRouter(cat, {"anthropic"}, "claude-opus-5")


def test_router_strategies_and_filters():
    cat = ModelCatalog([
        ModelInfo(id="claude-opus-5", provider="anthropic", performance_score=95),
        ModelInfo(id="cheap", provider="openai", performance_score=65, price_in=0.1, price_out=0.4),
        ModelInfo(id="strong", provider="openai", performance_score=90, price_in=3, price_out=12),
        ModelInfo(id="small-ctx", provider="openai", performance_score=92, context=8000),
        ModelInfo(id="unscored", provider="openai"),
    ])
    req = ModelRequirement(quality="low", min_context=32000)
    assert ModelRouter(cat, {"anthropic", "openai"}, "claude-opus-5", "cost_efficient").select(req, 95).model == "cheap"
    assert ModelRouter(cat, {"anthropic", "openai"}, "claude-opus-5", "quality_first").select(req, 95).model == "strong"
    assert ModelRouter(cat, {"anthropic", "openai"}, "claude-opus-5").select(req, 80).model == "cheap"
    with pytest.raises(NoEligibleModel):
        ModelRouter(cat, {"anthropic"}, "claude-opus-5").select(req, 95)


def test_dag_validation_and_ready():
    assert validate_dag({"W1": [], "W2": ["W1"]}) is None
    assert "cycle" in validate_dag({"a": ["b"], "b": ["a"]})
    assert "unknown" in validate_dag({"a": ["z"]})
    assert ready({"W1": [], "W2": ["W1"], "W3": []}, done=set(), issued={"W3"}) == ["W1"]
    assert ready({"W1": [], "W2": ["W1"]}, done={"W1"}, issued={"W1"}) == ["W2"]


def test_follow_up_work_orders_are_made_schedulable():
    from src.orchestration.director import normalize_follow_ups

    out = normalize_follow_ups(
        [
            {"id": "W2", "division": "engineering", "objective": "fix", "depends_on": ["W1", "ghost"]},
            {"id": "W9", "division": "nowhere", "objective": "unroutable", "depends_on": []},
            {"id": "W3", "division": "governance", "objective": "docs", "depends_on": ["W2"]},
        ],
        known={"W1", "W2"},
        divisions={"engineering", "governance", "hr"},
    )
    assert [w["division"] for w in out] == ["engineering", "governance"]  # unknown division dropped
    first, second = out
    assert first["id"] not in {"W1", "W2"} and second["id"] not in {"W1", "W2", first["id"]}
    assert first["depends_on"] == ["W1"]  # existing order kept, unknown removed
    assert second["depends_on"] == [first["id"]]  # reference follows the rename
    cyclic = normalize_follow_ups(
        [{"id": "W3", "division": "hr", "depends_on": ["W4"]}, {"id": "W4", "division": "hr", "depends_on": ["W3"]}],
        known={"W1"}, divisions={"hr"},
    )
    assert all(w["depends_on"] == [] for w in cyclic)


def test_next_free_id_skips_gaps():
    from src.orchestration.director import next_free_id, normalize_follow_ups

    assert next_free_id({"W1", "W2", "W4"}) == "W3"
    out = normalize_follow_ups([{"id": "W1", "division": "hr", "depends_on": []}],
                               known={"W1", "W2", "W4"}, divisions={"hr"})
    assert out[0]["id"] == "W3"
    malformed = normalize_follow_ups([{"id": "fix/auth", "division": "hr", "depends_on": []},
                                      {"id": "W9", "division": "hr", "depends_on": ["fix/auth"]}],
                                     known={"W1"}, divisions={"hr"})
    assert [w["id"] for w in malformed] == ["W2", "W9"] and malformed[1]["depends_on"] == ["W2"]


def test_merging_departments_keeps_team_ids_unique():
    from src.domain.seed import default_registry

    org = default_registry()
    org.add_department("ops", "Ops", "operations", "engineering")
    org.add_department("infra", "Infra", "infrastructure", "engineering")
    org.add_team("ops", "core", "Core", "x")
    org.add_team("ops", "core-infra", "Core Infra", "y")
    org.add_team("infra", "core", "Core", "z")
    org.merge_departments(["infra"], "ops", "Ops", "ops")
    ids = [t.id for t in org.department("ops").teams]
    assert len(ids) == len(set(ids)) and "core-infra-2" in ids


def test_the_default_management_model_is_a_packaged_claude_model():
    from src.config import AdwConfig
    from src.llm.catalog import ModelCatalog

    default = AdwConfig().models.management_model
    assert default == "claude-opus-5-5"  # user decision, 2026-09-25
    info = ModelCatalog.load().get(default)
    assert info.provider == "anthropic"
    ModelRouter(ModelCatalog.load(), {"anthropic"}, default)


def test_claude_fable_5_2_is_a_packaged_management_model_that_ranks_above_the_others():
    """The packaged catalog lists it, so naming it as the Management model needs no operator catalog, and
    every other packaged model stays below it for the lower tiers."""
    info = catalog().get("claude-fable-5-2")
    assert info.provider == "anthropic" and info.server_fallbacks and info.supports_effort
    assert (info.price_in, info.price_out, info.price_cache_read) == (8.0, 40.0, 0.20)
    assert all(info.performance_score > m.performance_score for m in catalog().all() if m.id != info.id)
    router = ModelRouter(catalog(), {"anthropic"}, "claude-fable-5-2")
    org = default_registry()
    router.assign(org)
    assert router.validate_hierarchy(org) == []

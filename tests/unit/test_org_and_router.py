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


def test_router_ranks_the_candidates_by_the_score_of_the_required_area():
    """``coding`` ranks for the domains code and test and ``writing`` for docs; the overall score ranks for the
    other domains and for a model without the area, and it alone decides which models a tier may use."""
    cat = ModelCatalog([
        ModelInfo(id="claude-opus-5", provider="anthropic", performance_score=95),
        ModelInfo(id="coder", provider="openai", performance_score=80, scores={"coding": 93, "writing": 60}),
        ModelInfo(id="writer", provider="openai", performance_score=82, scores={"coding": 61, "writing": 96}),
        ModelInfo(id="plain", provider="openai", performance_score=81),
        ModelInfo(id="top", provider="openai", performance_score=94, scores={"coding": 50, "writing": 50}),
    ])
    router = ModelRouter(cat, {"anthropic", "openai"}, "claude-opus-5", "quality_first")

    def chain(domain: str, ceiling: float = 90, quality: str = "low") -> list[str]:
        return router.select(ModelRequirement(domain=domain, quality=quality), ceiling).candidates

    assert chain("general") == chain("analysis") == ["writer", "plain", "coder"]  # 82, 81, 80
    assert chain("code") == chain("test") == ["coder", "plain", "writer"]  # 93, 81 (no area: overall), 61
    assert chain("docs") == ["writer", "plain", "coder"]  # 96, 81, 60
    # the ceiling compares the overall score: the coding score of "coder" above it does not shut that model
    # out, and the area scores of "top" below it do not let that model in
    assert "top" not in chain("code") and "top" not in chain("docs", ceiling=94)
    assert "top" in [m.id for m in router.eligible(ModelRequirement(domain="code"), 95)]
    # the quality floor is that of the required area: "high" keeps a model of 75 or more
    assert chain("docs", quality="high") == ["writer", "plain"] and chain("code", quality="high") == ["coder", "plain"]
    for strategy in ("balanced", "cost_efficient"):  # equal prices: the score decides in every strategy
        other = ModelRouter(cat, {"anthropic", "openai"}, "claude-opus-5", strategy)
        assert other.select(ModelRequirement(domain="code", quality="high"), 90).model == "coder"
        assert other.select(ModelRequirement(domain="docs", quality="high"), 90).model == "writer"


def test_a_model_without_the_score_of_the_required_area_does_not_pass_one_that_scores_higher_overall():
    """The overall score and the scores of an area are on different scales. A model that has scores by area but
    none in the required one is held at the area score of the candidates that score at least as high overall; a
    model the operator rated with the overall score alone keeps that score for every domain."""
    models = [
        ModelInfo(id="claude-opus-5", provider="anthropic", performance_score=95),
        ModelInfo(id="newer", provider="openai", performance_score=85, price_out=10, scores={"coding": 79, "writing": 86}),
        ModelInfo(id="older", provider="openai", performance_score=80, price_out=15, scores={"writing": 78}),
        ModelInfo(id="small", provider="openai", performance_score=70, price_out=5, scores={"coding": 70, "writing": 67}),
    ]

    def chain(strategy: str, ceiling: float = 90, quality: str = "low", extra: tuple[ModelInfo, ...] = ()) -> list[str]:
        router = ModelRouter(ModelCatalog([*models, *extra]), {"anthropic", "openai"}, "claude-opus-5", strategy)
        return router.select(ModelRequirement(domain="code", quality=quality), ceiling).candidates

    # "older" has no coding score: its overall 80 is held at the 79 of "newer", and the cheaper of the two leads
    assert chain("quality_first") == ["newer", "older", "small"]
    assert chain("balanced", quality="high") == ["newer", "older"]  # at 79 it still passes the floor of "high"
    # no candidate scores higher overall below this ceiling, so nothing holds its 80 back
    assert chain("quality_first", ceiling=85) == ["older", "small"]
    assert chain("balanced", ceiling=85, quality="high") == ["older"]
    rated = ModelInfo(id="rated", provider="openai", performance_score=82, price_out=12)  # no scores by area
    assert chain("quality_first", extra=(rated,)) == ["rated", "newer", "older"]


def test_a_score_of_an_area_that_ranks_no_domain_leaves_the_ranking_as_it_is():
    """``creativity`` and ``speed`` are shown on the model page and rank no domain. A model the operator rated
    with the overall score keeps that score for every domain when it gains one of them; a score of an area that
    does rank a domain makes it a model that lacks the score of the other."""
    rivals = [
        ModelInfo(id="claude-opus-5", provider="anthropic", performance_score=97),
        ModelInfo(id="writer", provider="openai", performance_score=96, price_out=25, scores={"coding": 90, "writing": 93}),
    ]

    def chain(domain: str, scores: dict[str, float]) -> list[str]:
        fast = ModelInfo(id="fast", provider="openai", performance_score=95, price_out=30, scores=scores)
        router = ModelRouter(ModelCatalog([*rivals, fast]), {"anthropic", "openai"}, "claude-opus-5", "quality_first")
        return router.select(ModelRequirement(domain=domain), 97).candidates

    for shown in ({}, {"speed": 90}, {"creativity": 9}, {"creativity": 9, "speed": 90}):
        assert chain("docs", shown) == ["fast", "writer"]  # its overall 95 against the writing 93
        assert chain("code", shown) == ["fast", "writer"]
        assert chain("general", shown) == ["writer", "fast"]  # overall 96 against overall 95
    # rated for code alone, its 95 is held at the writing 93 of "writer", and the cheaper of the two leads
    assert chain("docs", {"coding": 99, "speed": 90}) == ["writer", "fast"]
    assert chain("code", {"coding": 99, "speed": 90}) == ["fast", "writer"]


def test_the_packaged_claude_models_rank_for_code_as_they_rank_overall():
    """claude-sonnet-4-6 has no coding score. Its overall score of 80 does not put it ahead of claude-sonnet-5
    (coding 79, overall 85): with the Anthropic provider alone an agent of the domains code and test gets the
    models an agent of any domain gets, as it did before the catalog had scores by area."""
    catalog = ModelCatalog.load()
    for strategy in ("quality_first", "balanced", "cost_efficient"):
        router = ModelRouter(catalog, {"anthropic"}, "claude-opus-5-5", strategy)
        for quality in ("low", "medium", "high"):
            general = router.select(ModelRequirement(quality=quality), 95).candidates
            for domain in ("code", "test"):
                assert router.select(ModelRequirement(domain=domain, quality=quality), 95).candidates == general
    router = ModelRouter(catalog, {"anthropic"}, "claude-opus-5-5", "quality_first")
    assert router.select(ModelRequirement(domain="code"), 95).candidates == ["claude-sonnet-5", "claude-sonnet-4-6",
                                                                              "claude-haiku-4-5"]


def test_the_hierarchy_is_checked_by_the_overall_score_whatever_the_scores_by_area_are():
    cat = ModelCatalog([
        ModelInfo(id="claude-opus-5", provider="anthropic", performance_score=95),
        ModelInfo(id="lead", provider="openai", performance_score=90, scores={"coding": 70, "writing": 70}),
        ModelInfo(id="member", provider="openai", performance_score=80, scores={"coding": 99, "writing": 99}),
    ])
    router = ModelRouter(cat, {"anthropic", "openai"}, "claude-opus-5", "quality_first")
    org = default_registry()
    org.add_team("develop", "core", "Core", "python")
    org.add_worker("develop", "core", "alice", "Alice", "dev")
    router.assign(org)
    assert router.validate_hierarchy(org) == []
    dev = org.department("develop")
    assert dev.manager.model == "lead"  # the highest overall score below Management
    assert {a.model for team in dev.teams for a in [team.leader, *team.workers]} == {"member"}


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

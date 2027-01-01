"""Regressions of the adversarial bug audit (stage 2): configuration, catalog, tools and secrets edge cases."""

from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest
import yaml
from pydantic import ValidationError

from src.config import (
    MESSENGER_DISCORD,
    MESSENGER_FILE,
    MESSENGER_MEMORY,
    SANDBOX_DOCKER,
    SANDBOX_NONE,
    AdwConfig,
    MessengerConfig,
    ProviderConfig,
    SandboxConfig,
    WorkflowConfig,
    default_providers,
    unknown_keys,
)
from src.dashboard.settings import json_safe
from src.domain.org import ModelRequirement
from src.errors import SetupError
from src.llm.base import (
    ANTHROPIC_PROVIDER,
    CLI_LOGIN_KINDS,
    KIND_ANTHROPIC,
    KIND_ANTIGRAVITY,
    KIND_CLAUDE_CODE,
    KIND_CODEX,
    KIND_FAKE,
    KIND_GEMINI,
    KIND_OPENAI_COMPAT,
)
from src.llm.catalog import ModelCatalog, add_discovered_models
from src.llm.router import ModelRouter
from src.project import init_project
from src.secrets import SecretStore
from src.tools.base import ToolBox
from tests.conftest import fake_catalog, sh


def test_operator_catalog_entries_refine_packaged_models_instead_of_replacing_them(tmp_path, caplog):
    extra = tmp_path / "models.yaml"
    extra.write_text(yaml.safe_dump({"models": [
        {"id": "claude-opus-5-5", "provider": "anthropic", "performance_score": 97},
        {"id": "gpt-9", "provider": "openai", "performance_score": 80},
    ]}))
    with caplog.at_level("WARNING", logger="src.llm.catalog"):
        catalog = ModelCatalog.load(extra)
    opus = catalog.get("claude-opus-5-5")
    assert opus.performance_score == 97 and opus.price_in == 4.0 and opus.price_out == 20.0 and opus.supports_effort
    assert catalog.get("gpt-9").price_in == 0 and "gpt-9" in caplog.text and "no prices" in caplog.text
    extra.write_text("models: [not-a-mapping]\n")
    with pytest.raises(SetupError, match="models: 아래에 모델을 하나씩 나열한 목록"):
        ModelCatalog.load(extra)


def test_discovered_models_are_added_unscored_to_the_operator_catalog(tmp_path):
    path = tmp_path / ".adw" / "models.yaml"  # neither the file nor its directory exists yet
    discovered = {"openai": ["gpt-9", "gpt-9-mini"], "anthropic": ["claude-opus-5-5"]}  # the last one is packaged
    serving = set(discovered)
    added = add_discovered_models(path, discovered, serving)
    assert added == [{"id": "gpt-9", "provider": "openai"}, {"id": "gpt-9-mini", "provider": "openai"}]
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {"models": [
        {"id": "gpt-9", "provider": "openai", "performance_score": None},
        {"id": "gpt-9-mini", "provider": "openai", "performance_score": None}]}
    catalog = ModelCatalog.load(path)
    assert catalog.get("gpt-9").performance_score is None  # listed, never routed to until the operator scores it

    written = path.read_bytes()
    assert add_discovered_models(path, discovered, serving) == [] and path.read_bytes() == written  # nothing new
    assert not path.with_name("models.yaml.tmp").exists()


def test_a_login_provider_takes_the_packaged_models_of_a_provider_that_is_not_serving(tmp_path):
    """The ids of the Codex login are those of the OpenAI API, which the packaged catalog lists for ``openai``.
    They were never added, so a runtime without the API provider could not be staffed with them."""
    path = tmp_path / "models.yaml"
    discovered = {"codex": ["gpt-6.2-sol", "gpt-6.1-terra", "gpt-9"], "second": ["gpt-6.2-sol", "claude-opus-5-5"]}
    added = add_discovered_models(path, discovered, {"anthropic", "codex", "second"})
    assert added == [{"id": "gpt-6.2-sol", "provider": "codex"}, {"id": "gpt-6.1-terra", "provider": "codex"},
                     {"id": "gpt-9", "provider": "codex"}]  # one provider per id; anthropic serves its own model
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {"models": [
        {"id": "gpt-6.2-sol", "provider": "codex"}, {"id": "gpt-6.1-terra", "provider": "codex"},
        {"id": "gpt-9", "provider": "codex", "performance_score": None}]}
    packaged, catalog = ModelCatalog.load(), ModelCatalog.load(path)
    sol = catalog.get("gpt-6.2-sol")
    assert sol.provider == "codex" and packaged.get("gpt-6.2-sol").provider == "openai"
    assert sol.model_dump(exclude={"provider"}) == packaged.get("gpt-6.2-sol").model_dump(exclude={"provider"})
    assert sol.performance_score and sol.price_in and sol.scores
    # the packaged entry tells that the API provider cannot call tools with the model; the login provider can
    assert not packaged.get("gpt-6.1-terra").tool_calling and catalog.get("gpt-6.1-terra").tool_calling
    assert catalog.get("gpt-9").performance_score is None
    router = ModelRouter(catalog, {"anthropic", "codex"}, "claude-opus-5-5")
    assert {m.id for m in router.eligible(ModelRequirement(), 96)} >= {"gpt-6.2-sol", "gpt-6.1-terra"}

    written = path.read_bytes()
    assert add_discovered_models(path, discovered, {"anthropic", "codex", "second"}) == []
    assert path.read_bytes() == written  # an id of the file is never written again

    other = tmp_path / "other.yaml"  # the API provider serves: its packaged models stay with it
    assert add_discovered_models(other, {"codex": ["gpt-6.2-sol"]}, {"openai", "codex"}) == [] and not other.exists()


def test_a_catalog_written_before_the_scores_by_area_ranks_its_models_as_it_did(tmp_path):
    """An operator's ``performance_score`` ranked a model for every domain. The packaged scores by area of the
    same id do not take that over: the file of an earlier version selects the models it selected."""
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump({"models": [
        {"id": "claude-sonnet-5", "performance_score": 90},  # packaged: coding 79, below claude-sonnet-4-6
        {"id": "claude-sonnet-4-6", "performance_score": 88, "price_in": 1.0},
        {"id": "gpt-9", "provider": "openai", "performance_score": 89, "price_in": 2.0, "price_out": 8.0},
    ]}), encoding="utf-8")
    catalog = ModelCatalog.load(path)
    assert catalog.get("claude-sonnet-5").scores == {} and ModelCatalog.load().get("claude-sonnet-5").scores
    assert catalog.get("claude-sonnet-5").price_in == 2.0  # the other packaged values still carry over
    for strategy, chain in (("quality_first", ["claude-sonnet-5", "gpt-9", "claude-sonnet-4-6"]),
                            ("cost_efficient", ["gpt-9", "claude-sonnet-5", "claude-sonnet-4-6"])):
        router = ModelRouter(catalog, {"anthropic", "openai"}, "claude-opus-5-5", strategy)
        for domain in ("general", "code", "test", "docs", "analysis"):  # no domain ranked them differently
            assert router.select(ModelRequirement(domain=domain, quality="high"), 91, above=87).candidates == chain


def test_an_unscored_entry_of_an_earlier_sync_stays_unscored_when_the_packaged_catalog_gains_its_id(tmp_path):
    """The sync of an earlier version wrote ``performance_score: null`` for the ids it found. Such a model was
    never routed to; the scores the packaged catalog now has for the id do not change that."""
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump({"models": [
        {"id": "gpt-6.2-sol", "provider": "codex", "performance_score": None},
        {"id": "gemini-helium-high", "provider": "agy", "performance_score": None}]}), encoding="utf-8")
    catalog = ModelCatalog.load(path)
    for model_id, provider in (("gpt-6.2-sol", "codex"), ("gemini-helium-high", "agy")):
        info = catalog.get(model_id)
        assert (info.provider, info.performance_score, info.scores) == (provider, None, {})
        assert ModelCatalog.load().get(model_id).performance_score is not None
    router = ModelRouter(catalog, {"anthropic", "codex", "agy"}, "claude-opus-5-5")
    assert not {"gpt-6.2-sol", "gemini-helium-high"} & {m.id for m in router.eligible(ModelRequirement(), 96)}
    assert add_discovered_models(path, {"codex": ["gpt-6.2-sol"]}, {"anthropic", "codex"}) == []  # the operator's


def test_a_model_the_operator_registered_keeps_calling_tools_when_the_packaged_catalog_gains_its_id(tmp_path, caplog):
    """Before the packaged catalog listed gpt-6.1-terra and gpt-6-luna, an operator scored the entries the sync
    wrote for ``openai`` and the router assigned the two, with or without prices: an entry without
    ``tool_calling`` had the default, true. The packaged ``tool_calling: false`` of the ids does not take such a
    file's models out of the routing; a warning tells what the packaged catalog says of them."""
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump({"models": [
        {"id": "gpt-6.1-terra", "provider": "openai", "performance_score": 90, "price_in": 1.0, "price_out": 5.0},
        {"id": "gpt-6-luna", "provider": "openai", "performance_score": 80},  # routed to at $0 by that version
    ]}), encoding="utf-8")
    with caplog.at_level("WARNING", logger="src.llm.catalog"):
        catalog = ModelCatalog.load(path)
    assert catalog.get("gpt-6.1-terra").tool_calling and catalog.get("gpt-6-luna").tool_calling
    assert not ModelCatalog.load().get("gpt-6.1-terra").tool_calling  # without the file the packaged flag stands
    router = ModelRouter(catalog, {"anthropic", "openai"}, "claude-opus-5-5", "quality_first")
    for domain in ("general", "code", "docs"):  # the selections the earlier version made of the file
        assert router.select(ModelRequirement(domain=domain), 91, above=89).candidates == ["gpt-6.1-terra"]
        assert router.select(ModelRequirement(domain=domain), 81, above=79).candidates == ["gpt-6-luna",
                                                                                           "claude-sonnet-4-6"]
    warned = [r.getMessage() for r in caplog.records if "tool_calling: false" in r.getMessage()]
    assert len(warned) == 2 and "gpt-6.1-terra" in warned[0] and "gpt-6-luna" in warned[1]


def test_an_entry_that_only_changes_the_score_of_a_packaged_model_keeps_its_tool_calling(tmp_path, caplog):
    """An entry without a provider was not valid before the packaged catalog listed its id, so it can only
    refine the packaged model: a new overall score does not turn the packaged ``tool_calling: false`` over."""
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump({"models": [
        {"id": "gpt-6.1-terra", "performance_score": 94},
        {"id": "gpt-6-luna", "provider": "openai", "performance_score": 88, "tool_calling": False},
        {"id": "gpt-6.2-sol", "provider": "openai", "performance_score": 94},  # packaged: calls tools
    ]}), encoding="utf-8")
    with caplog.at_level("WARNING", logger="src.llm.catalog"):
        catalog = ModelCatalog.load(path)
    terra = catalog.get("gpt-6.1-terra")
    assert (terra.provider, terra.performance_score, terra.tool_calling, terra.scores) == ("openai", 94, False, {})
    assert not catalog.get("gpt-6-luna").tool_calling and catalog.get("gpt-6.2-sol").tool_calling
    router = ModelRouter(catalog, {"anthropic", "openai"}, "claude-opus-5-5", "quality_first")
    eligible = {m.id for m in router.eligible(ModelRequirement(), 96)}
    assert "gpt-6.2-sol" in eligible and not {"gpt-6.1-terra", "gpt-6-luna"} & eligible
    assert not [r for r in caplog.records if "tool_calling" in r.getMessage()]  # nothing was turned over


def test_an_entry_of_another_provider_keeps_calling_tools_with_a_model_the_packaged_provider_cannot(tmp_path):
    """An entry that leaves ``tool_calling`` out had the default, true. The packaged ``tool_calling: false`` of
    the same id describes the API of the packaged provider, so an entry of another provider does not inherit
    it; an entry of that provider that only refines the packaged one does."""
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump({"models": [
        {"id": "gpt-6.1-terra", "provider": "codex", "performance_score": 90, "price_in": 1.0, "price_out": 5.0},
        {"id": "gpt-6-luna", "price_in": 0.2}]}), encoding="utf-8")
    catalog = ModelCatalog.load(path)
    assert catalog.get("gpt-6.1-terra").tool_calling and catalog.get("gpt-6.1-terra").scores == {}
    assert ModelRouter(catalog, {"anthropic", "codex"}, "claude-opus-5-5").select(
        ModelRequirement(quality="high"), 96, above=89).model == "gpt-6.1-terra"
    luna = catalog.get("gpt-6-luna")  # the packaged provider's own entry: refined, the flag included
    assert (luna.provider, luna.price_in, luna.tool_calling) == ("openai", 0.2, False) and luna.scores


def test_scores_by_area_are_checked_and_refine_the_packaged_ones_one_by_one(tmp_path):
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump({"models": [
        {"id": "claude-sonnet-5", "scores": {"coding": 88, "speed": None}},
        {"id": "gpt-9", "provider": "openai", "performance_score": 80, "price_in": 1.0, "scores": None}]}),
        encoding="utf-8")
    catalog, packaged = ModelCatalog.load(path), ModelCatalog.load().get("claude-sonnet-5")
    sonnet = catalog.get("claude-sonnet-5")
    assert sonnet.scores == {"coding": 88, "writing": packaged.scores["writing"]}  # an empty area has no score
    assert (sonnet.score_for("code"), sonnet.score_for("test"), sonnet.score_for("docs")) == (88, 88, 86)
    assert sonnet.score_for("analysis") == sonnet.score_for("general") == sonnet.performance_score == 85
    assert catalog.get("gpt-9").scores == {} and catalog.get("gpt-9").score_for("code") == 80
    for scores, problem in (({"codng": 5}, "coding, writing, creativity, speed"), ({"coding": 101}, "100 이하"),
                            ({"speed": -1}, "0 이상"), ({"writing": "high"}, "숫자"), ("high", "짝지은")):
        path.write_text(yaml.safe_dump({"models": [{"id": "m", "provider": "p", "scores": scores}]}), encoding="utf-8")
        with pytest.raises(SetupError, match=problem):
            ModelCatalog.load(path)


def test_the_packaged_catalog_gives_every_model_what_the_router_and_the_ledger_need():
    """A packaged model is routed to as soon as its provider serves, without an operator's catalog."""
    models = ModelCatalog.load().all()
    by_provider: dict[str, list[str]] = {}
    for m in models:
        by_provider.setdefault(m.provider, []).append(m.id)
        assert m.performance_score is not None and 0 < m.performance_score <= 100, m.id
        assert m.price_in > 0 and m.price_out > 0 and m.price_out > m.price_in and m.context >= 200_000, m.id
        assert {"writing", "speed"} <= set(m.scores), m.id  # the two areas every listed model has a value for
    assert {p: len(ids) for p, ids in by_provider.items()} == {"anthropic": 7, "openai": 4, "gemini": 4,
                                                                "antigravity": 8}
    assert set(by_provider["openai"]) == {"gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"}
    assert set(by_provider["gemini"]) == {"gemini-4-carbon", "gemini-4-neon", "gemini-helium", "gemini-3.5-flash-lite"}
    assert set(by_provider["antigravity"]) == {f"{name}-{effort}" for name in ("gemini-helium", "gemini-4-hydrogen")
                                               for effort in ("low", "medium", "high", "xhigh")}
    # the API of the packaged provider does not call tools with these two (see the catalog file)
    assert {m.id for m in models if not m.tool_calling} == {"gpt-6.1-terra", "gpt-6-luna"}


def test_the_gemini_models_lead_the_writing_score_of_the_packaged_catalog():
    """User decision, 2026-12-31: Gemini writes documents best, so its writing scores are raised and the others
    lowered. The three large Gemini models rank above every model of another vendor."""
    catalog = ModelCatalog.load()
    gemini = [catalog.get(model_id).scores["writing"] for model_id in ("gemini-4-carbon", "gemini-4-neon", "gemini-helium")]
    others = [m.scores["writing"] for m in catalog.all() if not m.id.startswith("gemini")]
    assert min(gemini) > max(others)


def test_model_sync_accepts_an_emptied_catalog_and_keeps_the_operator_text_as_utf8(tmp_path):
    """The catalog is a UTF-8 file whatever the locale encoding is (cp949 on a Korean Windows)."""
    path = tmp_path / "models.yaml"
    for text in ("models:\n", "models: {}\n", "other: 1\n", ""):  # emptied list, empty mapping, key dropped, empty file
        path.write_text(text, encoding="utf-8")
        assert add_discovered_models(path, {"local": ["new-model"]}, {"local"}) == [
            {"id": "new-model", "provider": "local"}]
        assert yaml.safe_load(path.read_text(encoding="utf-8"))["models"] == [
            {"id": "new-model", "provider": "local", "performance_score": None}]

    path.write_text("note: 한글로 적은 메모\nmodels:\n  - id: scored\n    provider: local\n    performance_score: 50\n",
                    encoding="utf-8")
    assert add_discovered_models(path, {"local": ["scored", "new-model"]}, {"local"}) == [
        {"id": "new-model", "provider": "local"}]
    assert "한글로 적은 메모" in path.read_text(encoding="utf-8")  # readable, not \u escapes
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [m["id"] for m in saved["models"]] == ["scored", "new-model"] and saved["models"][0]["performance_score"] == 50

    for text in ("models: [unclosed\n", "- id: m\n", "models:\n  - id: m\n    provider: p\n    price_in: three\n"):
        path.write_text(text, encoding="utf-8")  # not YAML, a list instead of a mapping, a wrong type
        with pytest.raises(SetupError, match=str(path)):
            add_discovered_models(path, {"local": ["new-model"]}, {"local"})
        assert path.read_text(encoding="utf-8") == text  # a file the catalog cannot load is never rewritten


def test_workflow_and_tool_bounds_are_validated():
    with pytest.raises(ValidationError):
        AdwConfig.model_validate({"workflow": {"max_parallel_llm": 0}})  # a semaphore of 0 blocks every call
    for bad in ({"workflow": {"max_agent_turns": 0}}, {"workflow": {"budget_usd": 0}}, {"workflow": {"budget_usd": ".inf"}},
                {"tools": {"command_timeout": 0}}):
        with pytest.raises(ValidationError):
            AdwConfig.model_validate(bad)
    AdwConfig.model_validate({"workflow": {"max_feedback_rounds": 0, "max_rejects": 0}})


def test_a_review_limit_of_zero_is_never_reached():
    limited = WorkflowConfig(max_feedback_rounds=3, max_rejects=2)
    assert [limited.feedback_rounds_spent(n) for n in (0, 2, 3, 4)] == [False, False, True, True]
    assert [limited.rejects_spent(n) for n in (0, 1, 2, 3)] == [False, False, True, True]
    unlimited = WorkflowConfig(max_feedback_rounds=0, max_rejects=0)
    assert not any(unlimited.feedback_rounds_spent(n) or unlimited.rejects_spent(n) for n in (0, 1, 1000))


def test_unknown_configuration_keys_are_reported_not_refused(tmp_path, caplog):
    data = {"worflow": {"budget_usd": 5}, "workflow": {"budget": 5}, "models": {"providers": {"x": {"kind": "openai_compat"}}}}
    assert unknown_keys(AdwConfig, data) == ["worflow", "workflow.budget"]
    (tmp_path / ".adw").mkdir()
    (tmp_path / ".adw/config.yaml").write_text(yaml.safe_dump(data))
    with caplog.at_level("WARNING", logger="src.config"):
        cfg = AdwConfig.load(tmp_path)
    assert cfg.workflow.budget_usd == 20.0 and "workflow.budget" in caplog.text and "worflow" in caplog.text


def test_a_configuration_file_that_cannot_be_used_is_one_setup_error_naming_the_file(tmp_path):
    """Every start-up path reports it as one line (the application panel shows the message), not as a traceback."""
    (tmp_path / ".adw").mkdir()
    path = tmp_path / ".adw/config.yaml"
    for text in ("models:\n  providers:\n    anthropic:\n      kind: anthropik\n",  # a typo in a schema value
                 "models: [unclosed\n",  # not YAML
                 "- project: demo\n"):  # a list instead of a mapping
        path.write_text(text, encoding="utf-8")
        with pytest.raises(SetupError, match=r"^\.adw/config\.yaml: "):
            AdwConfig.load(tmp_path)


def test_a_section_of_the_wrong_shape_is_reported_by_the_path_of_the_item(tmp_path):
    """The providers used to be read out of the file before it was validated: a `models` section that is not a
    mapping raised an AttributeError there, and the operator was told neither which item nor what to enter."""
    (tmp_path / ".adw").mkdir()
    path = tmp_path / ".adw/config.yaml"
    for text, item in (("models: 5\n", "models"),
                       ("models:\n  providers: 5\n", "models.providers"),
                       ("models:\n  providers:\n    - anthropic\n", "models.providers"),
                       ("models:\n  providers:\n    deepseek: 5\n", "models.providers.deepseek")):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(SetupError) as refused:
            AdwConfig.load(tmp_path)
        assert str(refused.value) == f".adw/config.yaml: {item}: 이름과 값을 짝지은 형식으로 입력하세요."
    # a well-formed section still has its providers merged over the defaults, the defaults first
    path.write_text("models:\n  providers:\n    deepseek:\n      kind: openai_compat\n    anthropic:\n"
                    "      kind: claude_code\n", encoding="utf-8")
    providers = AdwConfig.load(tmp_path).models.providers
    assert list(providers) == ["anthropic", "openai", "gemini", "deepseek"]
    assert providers["anthropic"].kind == "claude_code" and providers["anthropic"].api_key_env is None


def test_the_discord_category_is_the_configured_name_or_the_project_name():
    """The channels of a project are grouped in a category of the Discord server: without a configured name the
    category carries the name of the project."""
    cfg = AdwConfig(project="demo")
    assert cfg.messenger.discord.category is None and cfg.discord_category() == "demo"
    cfg.messenger.discord.category = "  Team A  "
    assert cfg.discord_category() == "Team A"
    cfg.messenger.discord.category = "   "  # blank: the default
    assert cfg.discord_category() == "demo"
    assert AdwConfig(project="p" * 150).discord_category() == "p" * 100  # the length Discord accepts in a name
    with pytest.raises(ValidationError, match="at most 100 characters"):
        AdwConfig.model_validate({"messenger": {"discord": {"category": "c" * 101}}})


def test_a_new_project_keeps_a_numeric_looking_folder_name_a_string(tmp_path):
    for name in ("2026", "1.0", "no", "my repo", 'q"uote'):
        root = tmp_path / name
        root.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=root)
        assert init_project(root) == [".adw/config.yaml", ".adw/org/registry.yaml"]
        assert AdwConfig.load(root).project == name  # not an int, float or bool


def test_the_generated_config_does_not_enable_a_sandbox_without_the_project_tools(tmp_path):
    init_project(tmp_path)
    cfg = AdwConfig.load(tmp_path)
    # python:3.12-slim has neither pytest nor ruff: a docker sandbox needs an image the operator prepares
    assert cfg.tools.sandbox.kind == SANDBOX_NONE
    generated = (tmp_path / ".adw/config.yaml").read_text(encoding="utf-8")
    assert "kind: docker" in generated  # documented, commented out
    assert unknown_keys(AdwConfig, yaml.safe_load(generated)) == []  # no section the configuration no longer has


def test_a_configuration_file_with_the_removed_dashboard_section_still_loads(tmp_path, caplog):
    """Every file made from the earlier example has a ``dashboard`` section (bind address, port, token variable).
    The dashboard is served on the loopback address only now: the section is reported and ignored."""
    (tmp_path / ".adw").mkdir()
    (tmp_path / ".adw/config.yaml").write_text(
        "project: demo\ndashboard:\n  enabled: true\n  host: 0.0.0.0\n  port: 8765\n  allowed_hosts: [adw.example]\n"
        "workflow:\n  budget_usd: 7\n", encoding="utf-8")
    with caplog.at_level("WARNING", logger="src.config"):
        cfg = AdwConfig.load(tmp_path)
    assert cfg.workflow.budget_usd == 7 and not hasattr(cfg, "dashboard")
    assert "unknown setting dashboard is ignored" in caplog.text


def test_a_configuration_file_with_the_removed_checks_section_still_loads(tmp_path, caplog):
    """Every file made from the earlier example has a ``checks`` section (the commands of the final checks).
    The Director names those commands in its plan now: the section is reported and ignored."""
    (tmp_path / ".adw").mkdir()
    (tmp_path / ".adw/config.yaml").write_text(
        "project: demo\nchecks:\n  commands: [\"python -m pytest -q\"]\n  gate: true\n  max_fix_rounds: 3\n"
        "workflow:\n  budget_usd: 7\n", encoding="utf-8")
    with caplog.at_level("WARNING", logger="src.config"):
        cfg = AdwConfig.load(tmp_path)
    assert cfg.workflow.budget_usd == 7 and not hasattr(cfg, "checks")
    assert "unknown setting checks is ignored" in caplog.text


def test_a_relative_worktree_root_is_relative_to_the_project(tmp_path, monkeypatch, caplog):
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere" if (tmp_path / "elsewhere").mkdir() is None else tmp_path)
    cfg = AdwConfig(project="p")
    cfg.git.worktree_root = "../wt"
    assert cfg.worktree_root(project) == (tmp_path / "wt").resolve()
    cfg.git.worktree_root = "wt"
    with caplog.at_level("WARNING", logger="src.config"):
        assert cfg.worktree_root(project) == (project / "wt").resolve()
    assert caplog.text == ""  # GitService keeps a root inside the repository out of the repository's status


def test_worktrees_are_created_inside_the_project_unless_a_root_is_configured(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))  # the operator's ADW directory holds no worktrees
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(tmp_path)
    with caplog.at_level("WARNING", logger="src.config"):
        assert AdwConfig(project="another-name").worktree_root(project) == (project / ".adw" / "worktree").resolve()
        # a project root relative to the working directory: git and Python must agree on one absolute path
        assert AdwConfig(project="p").worktree_root(Path("repo")) == (project / ".adw" / "worktree").resolve()
    assert caplog.text == ""


async def test_tool_arguments_must_be_an_object(tmp_path):
    from src.tools.fs import fs_tools

    box = ToolBox("wkr:x", fs_tools(tmp_path, writable=True))
    with pytest.raises(ValueError, match="JSON object"):  # a tool error the model sees, not a failed turn
        await box.call("read_file", ["a"])  # type: ignore[arg-type]


def test_the_management_model_needs_a_performance_score():
    catalog = fake_catalog()
    catalog.get("claude-opus-5-5").performance_score = None
    with pytest.raises(SetupError, match="performance_score"):
        ModelRouter(catalog, {"fake"}, "claude-opus-5-5")


def test_non_finite_numbers_reach_the_page_as_text():
    assert json_safe({"a": float("inf"), "b": float("nan"), "c": 1.5}) == {"a": "inf", "b": "nan", "c": 1.5}


def test_secret_values_must_be_strings(tmp_path, caplog):
    store = SecretStore(tmp_path / "s.yaml")
    store.path.write_text("OPENAI_API_KEY: 0123\nGEMINI_API_KEY: '0123'\nANTHROPIC_API_KEY: yes\n")
    with caplog.at_level("WARNING", logger="src.secrets"):
        assert store.load() == {"GEMINI_API_KEY": "0123"}
    assert "must be quoted" in caplog.text and "OPENAI_API_KEY" in caplog.text


def test_git_helper_is_available(tmp_path: Path):
    sh("git", "--version", cwd=tmp_path)


def test_unattended_operation_settings_are_validated():
    for bad in ({"workflow": {"retry_backoff_minutes": [0]}}, {"workflow": {"retry_backoff_minutes": [1, -1]}},
                {"workflow": {"retry_backoff_minutes": [float("inf")]}}, {"workflow": {"retry_backoff_minutes": ["x"]}},
                {"messenger": {"type": "slack"}}, {"messenger": {"file": {"mirror": {"interval_seconds": 5}}}},
                {"messenger": {"file": {"mirror": {"branch": "ledger"}}}},  # not under adw/
                {"messenger": {"file": {"mirror": {"branch": "adw/r20261016-104925-a6fd"}}}},  # a run id: a run's prefix
                {"messenger": {"file": {"mirror": {"branch": "adw/../main"}}}}, {"messenger": {"file": {"mirror": {"branch": "adw/"}}}},
                {"logging": {"level": "TRACE"}}):
        with pytest.raises(ValidationError):
            AdwConfig.model_validate(bad)
    cfg = AdwConfig.model_validate({"workflow": {"retry_backoff_minutes": ["1.5", 30]}, "messenger": {
        "type": "file", "file": {"mirror": {"enabled": True, "branch": "adw/ledger-2", "interval_seconds": 10}}}})
    assert cfg.workflow.retry_backoff_minutes == [1.5, 30.0] and cfg.workflow.auto_resume
    assert cfg.messenger.file.mirror.branch == "adw/ledger-2" and cfg.messenger.file.fsync
    assert AdwConfig.model_validate({"workflow": {"retry_backoff_minutes": []}}).workflow.retry_backoff_minutes == []
    defaults = AdwConfig()
    assert defaults.workflow.retry_backoff_minutes == [1, 2, 4, 8, 16, 30] and defaults.messenger.type == "discord"
    assert not defaults.messenger.file.mirror.enabled and defaults.logging.trace_dir is None and defaults.logging.file is None
    assert unknown_keys(AdwConfig, {"messenger": {"file": {"mirror": {"interval": 1}}}, "logging": {"trace": "x"}}) \
        == ["messenger.file.mirror.interval", "logging.trace"]


def test_the_workflow_modes_are_read_through_one_property_each():
    defaults = AdwConfig().workflow
    assert defaults.enforces_ownership and not defaults.accepts_at_review_limit
    relaxed = AdwConfig.model_validate({"workflow": {"ownership": "off", "review_limit_action": "accept"}}).workflow
    assert not relaxed.enforces_ownership and relaxed.accepts_at_review_limit


def test_the_named_kinds_are_the_values_the_configuration_accepts():
    """The constants the code compares a kind with are the values the configuration models allow."""
    def allowed(model: type, field: str) -> set[str]:
        return set(get_args(model.model_fields[field].annotation))

    assert allowed(ProviderConfig, "kind") == {KIND_ANTHROPIC, KIND_CLAUDE_CODE, KIND_CODEX, KIND_ANTIGRAVITY,
                                               KIND_OPENAI_COMPAT, KIND_GEMINI, KIND_FAKE}
    assert CLI_LOGIN_KINDS == {KIND_CLAUDE_CODE, KIND_CODEX, KIND_ANTIGRAVITY}
    assert allowed(SandboxConfig, "kind") == {SANDBOX_NONE, SANDBOX_DOCKER}
    assert allowed(MessengerConfig, "type") == {MESSENGER_DISCORD, MESSENGER_MEMORY, MESSENGER_FILE}
    assert SandboxConfig().kind == SANDBOX_NONE and MessengerConfig().type == MESSENGER_DISCORD
    assert default_providers()[ANTHROPIC_PROVIDER].kind == KIND_ANTHROPIC


def test_operator_paths_default_under_adw_home_and_resolve_relative_to_the_project(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.chdir(tmp_path)  # the process's working directory never decides where a relative path lands
    cfg = AdwConfig(project="p")
    assert cfg.ledger_dir(project) == tmp_path / "home" / "ledger" / "proj"
    assert cfg.trace_dir(project) is None and cfg.log_file(project) is None
    cfg = AdwConfig.model_validate({"messenger": {"file": {"dir": "../ledger"}},
                                    "logging": {"trace_dir": "traces", "file": "~/adw.log"}})
    with caplog.at_level("WARNING", logger="src.config"):
        assert cfg.ledger_dir(project) == (tmp_path / "ledger").resolve()
        assert cfg.trace_dir(project) == (project / "traces").resolve()
        assert cfg.log_file(project) == (tmp_path / "h" / "adw.log").resolve()
    assert "logging.trace_dir" in caplog.text and "inside the repository" in caplog.text
    assert "messenger.file.dir" not in caplog.text and "logging.file" not in caplog.text

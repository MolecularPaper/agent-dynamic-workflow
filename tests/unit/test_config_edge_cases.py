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

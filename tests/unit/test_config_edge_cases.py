"""Regressions of the adversarial bug audit (stage 2): configuration, catalog, tools and secrets edge cases."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from adw.config import AdwConfig, SetupError, unknown_keys
from adw.dashboard.settings import json_safe
from adw.llm.catalog import ModelCatalog
from adw.llm.router import ModelRouter
from adw.secrets import SecretStore
from adw.tools.base import ToolBox
from tests.conftest import fake_catalog, sh


def test_operator_catalog_entries_refine_packaged_models_instead_of_replacing_them(tmp_path, caplog):
    extra = tmp_path / "models.yaml"
    extra.write_text(yaml.safe_dump({"models": [
        {"id": "claude-opus-5-5", "provider": "anthropic", "performance_score": 97},
        {"id": "gpt-9", "provider": "openai", "performance_score": 80},
    ]}))
    with caplog.at_level("WARNING", logger="adw.llm.catalog"):
        catalog = ModelCatalog.load(extra)
    opus = catalog.get("claude-opus-5-5")
    assert opus.performance_score == 97 and opus.price_in == 4.0 and opus.price_out == 20.0 and opus.supports_effort
    assert catalog.get("gpt-9").price_in == 0 and "gpt-9" in caplog.text and "no prices" in caplog.text
    extra.write_text("models: [not-a-mapping]\n")
    with pytest.raises(SetupError, match="mappings"):
        ModelCatalog.load(extra)


def test_workflow_and_tool_bounds_are_validated():
    with pytest.raises(ValidationError):
        AdwConfig.model_validate({"workflow": {"max_parallel_llm": 0}})  # a semaphore of 0 blocks every call
    for bad in ({"workflow": {"max_agent_turns": 0}}, {"workflow": {"budget_usd": 0}}, {"workflow": {"budget_usd": ".inf"}},
                {"tools": {"command_timeout": 0}}, {"dashboard": {"port": 70000}}):
        with pytest.raises(ValidationError):
            AdwConfig.model_validate(bad)
    AdwConfig.model_validate({"workflow": {"max_feedback_rounds": 0, "max_rejects": 0}})


def test_unknown_configuration_keys_are_reported_not_refused(tmp_path, caplog):
    data = {"worflow": {"budget_usd": 5}, "workflow": {"budget": 5}, "models": {"providers": {"x": {"kind": "openai_compat"}}}}
    assert unknown_keys(AdwConfig, data) == ["worflow", "workflow.budget"]
    (tmp_path / ".adw").mkdir()
    (tmp_path / ".adw/config.yaml").write_text(yaml.safe_dump(data))
    with caplog.at_level("WARNING", logger="adw.config"):
        cfg = AdwConfig.load(tmp_path)
    assert cfg.workflow.budget_usd == 20.0 and "workflow.budget" in caplog.text and "worflow" in caplog.text


def test_a_relative_worktree_root_is_relative_to_the_project(tmp_path, monkeypatch, caplog):
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere" if (tmp_path / "elsewhere").mkdir() is None else tmp_path)
    cfg = AdwConfig(project="p")
    cfg.git.worktree_root = "../wt"
    assert cfg.worktree_root(project) == (tmp_path / "wt").resolve()
    cfg.git.worktree_root = "wt"
    with caplog.at_level("WARNING", logger="adw.config"):
        assert cfg.worktree_root(project) == (project / "wt").resolve()
    assert "inside the repository" in caplog.text


async def test_tool_arguments_must_be_an_object(tmp_path):
    from adw.tools.fs import fs_tools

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
    with caplog.at_level("WARNING", logger="adw.secrets"):
        assert store.load() == {"GEMINI_API_KEY": "0123"}
    assert "must be quoted" in caplog.text and "OPENAI_API_KEY" in caplog.text


def test_git_helper_is_available(tmp_path: Path):
    sh("git", "--version", cwd=tmp_path)

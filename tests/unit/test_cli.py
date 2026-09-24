from __future__ import annotations

import asyncio
from pathlib import Path

from typer.testing import CliRunner

from adw.cli import app
from adw.domain.envelope import MsgType
from adw.messaging.memory_transport import InMemoryMessenger
from tests.conftest import sh

runner = CliRunner()


def _project(tmp_path: Path) -> Path:
    sh("git", "init", "-q", "-b", "main", cwd=tmp_path)
    assert runner.invoke(app, ["init", "--project", str(tmp_path)]).exit_code == 0
    return tmp_path


def test_models_check_reports_missing_providers_instead_of_crashing(tmp_path, monkeypatch):
    root = _project(tmp_path)
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    result = runner.invoke(app, ["models", "check", "--project", str(root)])
    assert result.exit_code == 1 and "cannot staff" in result.output + (result.stderr or "")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    result = runner.invoke(app, ["models", "check", "--project", str(root)])
    assert result.exit_code == 0 and "hierarchy OK" in result.output


def test_status_and_cancel_do_not_need_llm_keys(tmp_path, monkeypatch):
    root = _project(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    messenger = InMemoryMessenger()
    monkeypatch.setattr("adw.cli._messenger", lambda _root: messenger)

    result = runner.invoke(app, ["cancel", "r1", "--project", str(root)])
    assert result.exit_code == 0, result.output
    assert [m.envelope.type for m in asyncio.run(messenger.history("r1"))] == [MsgType.CANCEL]

    result = runner.invoke(app, ["status", "r1", "--project", str(root)])
    assert result.exit_code == 0, result.output


def test_models_sync_explains_a_provider_that_cannot_list_models(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from adw.llm.claude_code_provider import ClaudeCodeProvider

    root = _project(tmp_path)
    monkeypatch.setattr("adw.agents.factory.build_providers",
                        lambda cfg, catalog: {"anthropic": ClaudeCodeProvider(sdk=SimpleNamespace())})
    result = runner.invoke(app, ["models", "sync", "--project", str(root)])
    assert result.exit_code == 0, result.output
    assert "claude_code cannot list models; add them to the catalog by hand" in result.output

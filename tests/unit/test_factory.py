from __future__ import annotations

from pathlib import Path

import pytest

from adw.agents.factory import build_providers, build_runtime, load_catalog
from adw.config import AdwConfig, ProviderConfig
from adw.llm.anthropic_provider import AnthropicProvider
from adw.llm.claude_code_provider import ClaudeCodeProvider
from adw.llm.openai_compat_provider import OpenAICompatProvider
from adw.messaging.memory_transport import InMemoryMessenger


def _config(tmp_path: Path, **providers: ProviderConfig) -> AdwConfig:
    cfg = AdwConfig.load(tmp_path)
    cfg.models.providers.update(providers)
    return cfg


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)


def test_providers_are_built_only_when_usable(tmp_path, monkeypatch):
    cfg = _config(tmp_path, local=ProviderConfig(kind="openai_compat", base_url="http://localhost:11434/v1"))
    providers = build_providers(cfg, load_catalog(cfg, tmp_path))
    assert set(providers) == {"local"}  # keyless defaults are skipped, a keyless local server is not
    assert isinstance(providers["local"], OpenAICompatProvider)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    providers = build_providers(cfg, load_catalog(cfg, tmp_path))
    assert isinstance(providers["anthropic"], AnthropicProvider)


def test_the_claude_code_login_can_stand_in_for_the_anthropic_key(tmp_path):
    pytest.importorskip("claude_agent_sdk", reason="claude-agent-sdk (the claude-code extra) is not installed")
    with pytest.raises(RuntimeError, match="claude_code"):
        build_runtime(tmp_path, InMemoryMessenger(), _config(tmp_path))

    cfg = _config(tmp_path, anthropic=ProviderConfig(kind="claude_code", cli_path="/opt/claude/bin/claude"))
    providers = build_providers(cfg, load_catalog(cfg, tmp_path))
    assert isinstance(providers["anthropic"], ClaudeCodeProvider)
    assert providers["anthropic"].cli_path == "/opt/claude/bin/claude"
    assert build_runtime(tmp_path, InMemoryMessenger(), cfg) is not None


def test_running_commands_on_the_host_is_warned_about_at_start_up(tmp_path, caplog, monkeypatch):
    """kind: none is the default; the log must say what it means (host execution as this user, environment
    readable by the code that runs) so an operator of an untrusted repository switches to docker."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    cfg = _config(tmp_path)
    with caplog.at_level("WARNING", logger="adw.agents.factory"):
        build_runtime(tmp_path, InMemoryMessenger(), cfg)
    assert "tools.sandbox.kind is none" in caplog.text and "docker" in caplog.text
    caplog.clear()
    cfg.tools.sandbox.kind = "docker"
    monkeypatch.setattr("adw.agents.factory.shutil.which", lambda _p: "/usr/bin/docker")
    with caplog.at_level("WARNING", logger="adw.agents.factory"):
        build_runtime(tmp_path, InMemoryMessenger(), cfg)
    assert "tools.sandbox.kind is none" not in caplog.text

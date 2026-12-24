from __future__ import annotations

import sys
from pathlib import Path

import pytest

from src.agents.factory import (
    build_app,
    build_providers,
    build_router,
    build_runtime,
    catalog_file,
    load_catalog,
)
from src.config import MODELS_PATH, AdwConfig, ProviderConfig
from src.errors import SetupError
from src.llm.anthropic_provider import AnthropicProvider
from src.llm.antigravity_provider import AntigravityProvider
from src.llm.claude_code_provider import ClaudeCodeProvider
from src.llm.codex_provider import CodexProvider
from src.llm.openai_compat_provider import OpenAICompatProvider
from src.messaging.memory_transport import InMemoryMessenger
from tests.conftest import stand_in_program


def _config(tmp_path: Path, **providers: ProviderConfig) -> AdwConfig:
    cfg = AdwConfig.load(tmp_path)
    cfg.models.providers.update(providers)
    return cfg


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)


def test_the_operator_catalog_is_the_configured_file_or_the_default_one_in_the_project(tmp_path):
    cfg = _config(tmp_path)
    assert catalog_file(cfg, tmp_path) == tmp_path / MODELS_PATH == tmp_path / ".adw/models.yaml"
    cfg.models.catalog_path = "conf/models.yaml"
    assert catalog_file(cfg, tmp_path) == tmp_path / "conf/models.yaml"  # relative to the project
    elsewhere = tmp_path.parent / "elsewhere" / "models.yaml"
    cfg.models.catalog_path = str(elsewhere)
    assert catalog_file(cfg, tmp_path) == elsewhere
    (tmp_path / "conf").mkdir()
    catalog = "models:\n  - id: local-model\n    provider: local\n    performance_score: 10\n"
    (tmp_path / "conf/models.yaml").write_text(catalog, encoding="utf-8")
    cfg.models.catalog_path = "conf/models.yaml"
    assert load_catalog(cfg, tmp_path).get("local-model").provider == "local"


def test_the_router_takes_the_management_model_and_the_provider_kinds_from_the_configuration(tmp_path):
    cfg = _config(tmp_path)
    router = build_router(cfg, load_catalog(cfg, tmp_path), {"anthropic"})
    assert router.available == {"anthropic"}
    assert (router.management_model, router.strategy) == (cfg.models.management_model, cfg.models.strategy)
    cfg.models.providers["anthropic"] = ProviderConfig(kind="openai_compat", base_url="http://localhost:1/v1")
    with pytest.raises(SetupError, match="Claude 모델이 아닙니다"):  # the configured kind is not a Claude provider
        build_router(cfg, load_catalog(cfg, tmp_path), {"anthropic"})


def test_a_management_model_the_catalog_does_not_list_is_a_setup_error(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    cfg = _config(tmp_path)
    cfg.models.management_model = "claude-typo"
    message = r"'Management 모델'에 적은 모델\(claude-typo\)이 모델 목록에 없습니다"
    with pytest.raises(SetupError, match=message):
        build_router(cfg, load_catalog(cfg, tmp_path), {"anthropic"})
    for serve in (True, False):  # the observing runtime reads the same configuration
        with pytest.raises(SetupError, match=message):
            build_app(tmp_path, InMemoryMessenger(), cfg, serve=serve)


def test_the_claude_code_kind_without_its_sdk_is_a_setup_error_naming_the_extra(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)  # the optional extra is not installed
    cfg = _config(tmp_path, anthropic=ProviderConfig(kind="claude_code", cli_path="/opt/claude"))
    with pytest.raises(SetupError, match="'claude-code' 추가 구성 요소를 설치하세요"):
        build_providers(cfg, load_catalog(cfg, tmp_path))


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

    cli = stand_in_program(tmp_path / "tools", "claude")
    cfg = _config(tmp_path, anthropic=ProviderConfig(kind="claude_code", cli_path=cli))
    providers = build_providers(cfg, load_catalog(cfg, tmp_path))
    assert isinstance(providers["anthropic"], ClaudeCodeProvider)
    assert providers["anthropic"].cli_path == cli
    assert build_runtime(tmp_path, InMemoryMessenger(), cfg) is not None


def test_the_codex_kind_is_built_where_the_codex_program_is_and_reads_no_key(tmp_path, monkeypatch):
    monkeypatch.setattr("src.paths.shutil.which", lambda name: None)
    cfg = _config(tmp_path, codex=ProviderConfig(kind="codex"))
    assert not cfg.models.providers["codex"].available()
    assert "codex" not in build_providers(cfg, load_catalog(cfg, tmp_path))  # this machine has no codex program

    monkeypatch.setattr("src.paths.shutil.which", lambda name: f"/usr/local/bin/{name}")
    provider = build_providers(cfg, load_catalog(cfg, tmp_path))["codex"]
    assert isinstance(provider, CodexProvider) and provider.cli_path is None  # found on PATH when the turn starts

    monkeypatch.setattr("src.paths.shutil.which", lambda name: None)
    cfg = _config(tmp_path, codex=ProviderConfig(kind="codex", cli_path="/opt/codex/bin/codex"))
    provider = build_providers(cfg, load_catalog(cfg, tmp_path))["codex"]
    assert isinstance(provider, CodexProvider) and provider.cli_path == "/opt/codex/bin/codex"


def test_the_antigravity_kind_is_built_where_the_agy_program_is_and_reads_no_key(tmp_path, monkeypatch):
    looked_for: list[str] = []
    monkeypatch.setattr("src.paths.shutil.which", lambda name: looked_for.append(name))
    cfg = _config(tmp_path, antigravity=ProviderConfig(kind="antigravity"))
    assert not cfg.models.providers["antigravity"].available() and looked_for == ["agy"]
    assert "antigravity" not in build_providers(cfg, load_catalog(cfg, tmp_path))  # this machine has no agy program

    monkeypatch.setattr("src.paths.shutil.which", lambda name: f"/usr/local/bin/{name}")
    provider = build_providers(cfg, load_catalog(cfg, tmp_path))["antigravity"]
    assert isinstance(provider, AntigravityProvider) and provider.cli_path is None  # found on PATH for every turn

    monkeypatch.setattr("src.paths.shutil.which", lambda name: None)
    cfg = _config(tmp_path, antigravity=ProviderConfig(kind="antigravity", cli_path="/opt/agy/bin/agy"))
    provider = build_providers(cfg, load_catalog(cfg, tmp_path))["antigravity"]
    assert isinstance(provider, AntigravityProvider) and provider.cli_path == "/opt/agy/bin/agy"


def test_running_commands_on_the_host_is_warned_about_at_start_up(tmp_path, caplog, monkeypatch):
    """kind: none is the default; the log must say what it means (host execution as this user, environment
    readable by the code that runs) so an operator of an untrusted repository switches to docker."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    cfg = _config(tmp_path)
    with caplog.at_level("WARNING", logger="src.agents.factory"):
        build_runtime(tmp_path, InMemoryMessenger(), cfg)
    assert "tools.sandbox.kind is none" in caplog.text and "docker" in caplog.text
    caplog.clear()
    cfg.tools.sandbox.kind = "docker"
    monkeypatch.setattr("src.agents.factory.shutil.which", lambda _p: "/usr/bin/docker")
    with caplog.at_level("WARNING", logger="src.agents.factory"):
        build_runtime(tmp_path, InMemoryMessenger(), cfg)
    assert "tools.sandbox.kind is none" not in caplog.text


def test_only_a_serving_runtime_receives_the_commands_of_its_messenger(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    cfg = _config(tmp_path)
    messenger = InMemoryMessenger()

    serving = build_app(tmp_path, messenger, cfg, serve=True)
    assert messenger.commands is serving and serving.messenger is messenger

    monkeypatch.delenv("ANTHROPIC_API_KEY")
    observer = build_app(tmp_path, messenger, cfg, serve=False)  # needs no key; the transport is reused
    assert messenger.commands is None and observer.messenger is messenger
    with pytest.raises(SetupError, match="Claude가 준비되지 않았습니다"):
        build_app(tmp_path, messenger, cfg, serve=True)

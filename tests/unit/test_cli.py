from __future__ import annotations

import asyncio
from pathlib import Path

from typer.testing import CliRunner

from src.cli import app
from src.domain.envelope import MsgType
from src.messaging.memory_transport import InMemoryMessenger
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
    monkeypatch.setattr("src.cli._messenger", lambda _root: messenger)

    from src.domain.envelope import Envelope

    asyncio.run(messenger.post(Envelope(run="r1", type=MsgType.DIRECTIVE, sender="user", to="director", summary="d",
                                        payload={"instruction": "x", "base_branch": "main", "requested_by": "u"})))
    result = runner.invoke(app, ["cancel", "r1", "--project", str(root)])
    assert result.exit_code == 0, result.output
    assert [m.envelope.type for m in asyncio.run(messenger.history("r1"))] == [MsgType.DIRECTIVE, MsgType.CANCEL]

    result = runner.invoke(app, ["status", "r1", "--project", str(root)])
    assert result.exit_code == 0, result.output

    # a run the messenger does not know: exit 1, and no CANCEL posted into a new thread (it would look like a run)
    for command in ("cancel", "status"):
        result = runner.invoke(app, [command, "r2", "--project", str(root)])
        assert result.exit_code == 1 and "run r2 not found" in result.output, result.output
    assert asyncio.run(messenger.history("r2")) == []


def test_models_sync_explains_a_provider_that_cannot_list_models(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from src.llm.claude_code_provider import ClaudeCodeProvider

    root = _project(tmp_path)
    monkeypatch.setattr("src.agents.factory.build_providers",
                        lambda cfg, catalog: {"anthropic": ClaudeCodeProvider(sdk=SimpleNamespace())})
    result = runner.invoke(app, ["models", "sync", "--project", str(root)])
    assert result.exit_code == 0, result.output
    assert "claude_code cannot list models; add them to the catalog by hand" in result.output


def test_setup_problems_are_reported_in_one_line(tmp_path, monkeypatch):
    root = _project(tmp_path)
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("shutil.which", lambda name: None)  # no `claude` CLI either

    result = runner.invoke(app, ["status", "r1", "--project", str(root)])
    assert result.exit_code == 1
    assert "error: environment variable DISCORD_BOT_TOKEN is not set" in result.output
    assert "Traceback" not in result.output and not isinstance(result.exception, RuntimeError)

    result = runner.invoke(app, ["run", "do it", "--local", "--project", str(root)])
    assert result.exit_code == 1 and "error: Management agents require Claude" in result.output


def test_configuration_mistakes_on_the_startup_path_are_reported_in_one_line(tmp_path, monkeypatch):
    import sys

    import yaml

    root = _project(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    cfg_path = root / ".adw/config.yaml"
    original = cfg_path.read_text()
    cfg = yaml.safe_load(original)

    cfg["models"]["management_model"] = "claude-typo"
    cfg_path.write_text(yaml.safe_dump(cfg))
    for args in (["models", "check"], ["run", "do it", "--local"]):
        result = runner.invoke(app, [*args, "--project", str(root)])
        assert result.exit_code == 1, result.output
        assert "error: models.management_model: model claude-typo is not in the catalog" in result.output

    cfg = yaml.safe_load(original)
    cfg["models"]["providers"] = {"anthropic": {"kind": "claude_code", "cli_path": "/opt/claude"}}
    cfg_path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)  # the optional extra is not installed
    result = runner.invoke(app, ["run", "do it", "--local", "--project", str(root)])
    assert result.exit_code == 1 and "install the 'claude-code' extra" in result.output

    cfg = yaml.safe_load(original)
    cfg["messenger"]["discord"]["guild_id"] = None
    cfg_path.write_text(yaml.safe_dump(cfg))
    result = runner.invoke(app, ["cancel", "r1", "--project", str(root)])
    assert result.exit_code == 1 and "error: messenger.discord.guild_id must be configured" in result.output


def test_an_invalid_config_file_and_models_sync_report_setup_errors_in_one_line(tmp_path, monkeypatch):
    import sys

    import yaml

    root = _project(tmp_path)
    cfg_path = root / ".adw/config.yaml"
    original = cfg_path.read_text()

    cfg = yaml.safe_load(original)
    cfg["models"]["providers"] = {"anthropic": {"kind": "anthropik"}}  # typo in a schema value
    cfg_path.write_text(yaml.safe_dump(cfg))
    for args in (["status", "r1"], ["models", "list"], ["models", "check"]):
        result = runner.invoke(app, [*args, "--project", str(root)])
        assert result.exit_code == 1, (args, result.output)
        assert result.output.startswith("error: .adw/config.yaml:") and "Traceback" not in result.output

    cfg_path.write_text("models: [unclosed\n")  # not YAML
    result = runner.invoke(app, ["models", "list", "--project", str(root)])
    assert result.exit_code == 1 and result.output.startswith("error: .adw/config.yaml:")

    cfg = yaml.safe_load(original)
    cfg["models"]["providers"] = {"anthropic": {"kind": "claude_code", "cli_path": "/opt/claude"}}
    cfg_path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)
    result = runner.invoke(app, ["models", "sync", "--project", str(root)])
    assert result.exit_code == 1 and "install the 'claude-code' extra" in result.output


def test_an_invalid_operator_model_catalog_is_reported_in_one_line(tmp_path, monkeypatch):
    root = _project(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    catalog = root / ".adw/models.yaml"
    for text in ("models:\n  - id: m\n    provider: openai\n    price_in: three dollars\n",  # wrong type
                 "models: [unclosed\n",  # not YAML
                 "- id: m\n"):  # a list instead of a mapping
        catalog.write_text(text)
        for args in (["models", "list"], ["models", "check"], ["run", "do it", "--local"]):
            result = runner.invoke(app, [*args, "--project", str(root)])
            assert result.exit_code == 1, (text, args, result.output)
            assert result.output.startswith(f"error: {catalog}:") and "Traceback" not in result.output


def test_models_sync_accepts_an_emptied_operator_catalog(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import yaml

    root = _project(tmp_path)
    catalog = root / ".adw/models.yaml"

    async def list_models():
        return ["new-model"]

    monkeypatch.setattr("src.agents.factory.build_providers",
                        lambda cfg, catalog: {"local": SimpleNamespace(list_models=list_models)})
    for text in ("models:\n", "models: {}\n", "other: 1\n"):  # emptied list, empty mapping, key dropped
        catalog.write_text(text)
        result = runner.invoke(app, ["models", "sync", "--project", str(root)])
        assert result.exit_code == 0, (text, result.output)
        added = yaml.safe_load(catalog.read_text())["models"]
        assert added == [{"id": "new-model", "provider": "local", "performance_score": None}]


def test_models_commands_read_the_operator_files_as_utf8(tmp_path, monkeypatch):
    """The catalog and the registry are UTF-8 files whatever the locale encoding is (cp949 on a Korean Windows)."""
    from types import SimpleNamespace

    import yaml

    from src.domain.org import REGISTRY_PATH

    root = _project(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    registry = root / REGISTRY_PATH
    registry.write_text(registry.read_text(encoding="utf-8") + "# 한글로 적은 메모\n", encoding="utf-8")
    result = runner.invoke(app, ["models", "check", "--project", str(root)])
    assert result.exit_code == 0 and "hierarchy OK" in result.output, result.output

    catalog = root / ".adw/models.yaml"
    catalog.write_text("note: 한글로 적은 메모\nmodels: []\n", encoding="utf-8")

    async def list_models():
        return ["new-model"]

    monkeypatch.setattr("src.agents.factory.build_providers",
                        lambda cfg, catalog: {"local": SimpleNamespace(list_models=list_models)})
    result = runner.invoke(app, ["models", "sync", "--project", str(root)])
    assert result.exit_code == 0, result.output
    saved = yaml.safe_load(catalog.read_text(encoding="utf-8"))
    assert saved["note"] == "한글로 적은 메모" and [m["id"] for m in saved["models"]] == ["new-model"]


def test_the_generated_config_does_not_enable_a_sandbox_without_the_project_tools(tmp_path):
    from src.config import AdwConfig

    root = _project(tmp_path)
    cfg = AdwConfig.load(root)
    # python:3.12-slim has neither pytest nor ruff: a docker sandbox needs an image the operator prepares
    assert cfg.tools.sandbox.kind == "none"
    assert "kind: docker" in (root / ".adw/config.yaml").read_text()  # documented, commented out


def test_dashboard_command_serves_without_llm_keys(tmp_path, monkeypatch):
    root = _project(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    messenger = InMemoryMessenger()
    monkeypatch.setattr("src.cli._messenger", lambda _root: messenger)
    urls: list[str] = []

    async def stop_immediately() -> None:
        import httpx

        async with httpx.AsyncClient() as client:  # the page is up while the command waits
            res = await client.get(urls[0] + "api/overview")
            assert res.status_code == 200 and res.json()["health"] == {"live": False}

    original = __import__("src.cli", fromlist=["_start_dashboard"])._start_dashboard

    async def record(runtime, host, port, live):
        server = await original(runtime, host, port, live)
        urls.append(server.url)
        return server

    monkeypatch.setattr("src.cli._start_dashboard", record)
    monkeypatch.setattr("src.cli._wait_forever", stop_immediately)
    result = runner.invoke(app, ["dashboard", "--port", "0", "--project", str(root)])
    assert result.exit_code == 0, result.output
    assert "dashboard at http://127.0.0.1:" in result.output


def test_message_only_commands_use_an_observe_only_messenger(tmp_path, monkeypatch):
    root = _project(tmp_path)
    cfg = root / ".adw" / "config.yaml"
    cfg.write_text(cfg.read_text().replace("guild_id: 123456789012345678", "guild_id: 42"))
    from src.cli import _messenger

    messenger = _messenger(root)
    assert messenger.register_commands is False and messenger.tree.get_commands() == []


def test_cli_commands_export_the_saved_secrets_before_reading_the_config(tmp_path, monkeypatch):
    from src.secrets import SecretStore

    root = _project(tmp_path)
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    SecretStore().set("ANTHROPIC_API_KEY", "sk-ant-saved-in-the-dashboard", environ={})
    result = runner.invoke(app, ["models", "check", "--project", str(root)])
    assert result.exit_code == 0 and "hierarchy OK" in result.output  # the key came from $ADW_HOME/secrets.yaml
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # `run --local` builds its runtime itself: it must export the saved secrets like every other command
    # (reaching the base-branch check proves the provider set-up passed with the stored key)
    result = runner.invoke(app, ["run", "hello", "--local", "--base", "no-such-branch", "--project", str(root)])
    out = result.output + (result.stderr or "")
    assert "Management agents require Claude" not in out, out
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)



def test_an_unreadable_secrets_file_ends_a_command_with_one_line(tmp_path, monkeypatch):
    root = _project(tmp_path)
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    for content in (b"ANTHROPIC_API_KEY: [\n", "ANTHROPIC_API_KEY: \"key-\ud55c\uae00-1234567890\"\n".encode("cp949")):
        (tmp_path / "home/secrets.yaml").write_bytes(content)  # a YAML syntax error; a file that is not UTF-8
        result = runner.invoke(app, ["models", "list", "--project", str(root)])
        out = result.output + (result.stderr or "")
        assert result.exit_code == 1, out
        assert "error:" in out and "secrets.yaml" in out and "Traceback" not in out


def test_init_keeps_a_numeric_looking_folder_name_a_string(tmp_path):
    from src.config import AdwConfig
    from src.project import init_project

    for name in ("2026", "1.0", "no", "my repo", 'q"uote'):
        root = tmp_path / name
        root.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=root)
        assert init_project(root) == [".adw/config.yaml", ".adw/org/registry.yaml"]
        assert AdwConfig.load(root).project == name  # not an int, float or bool

"""Checks before the runtime starts: every problem of the start in one pass, by the checks of the start path
itself, and the warning for a Claude Code that has no login. No real program is run: the CLI is a double."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import src.gitops.service as git_service
import src.paths as paths
from src.agents.factory import build_app, require_cli_paths, require_management_provider
from src.config import AdwConfig, ProviderConfig
from src.diagnosis import AT_START, RESTART, diagnose
from src.errors import SetupError
from src.messaging.memory_transport import InMemoryMessenger
from src.preflight import login_warning, start_errors
from src.problems import (
    CLAUDE_CODE_LOGIN,
    CLAUDE_CODE_MISSING,
    CLAUDE_UNAVAILABLE,
    CLI_PATH_INVALID,
    DISCORD_GUILD_UNREACHABLE,
    DISCORD_TOKEN_MISSING,
    DOCKER_MISSING,
    GIT_MISSING,
    MANAGEMENT_MODEL_INVALID,
)
from tests.conftest import stand_in_program


def _config(messenger: str = "memory") -> AdwConfig:
    cfg = AdwConfig(project="demo")
    cfg.messenger.type = messenger  # type: ignore[assignment]
    return cfg


def test_a_project_that_can_start_has_no_start_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    assert start_errors(tmp_path, _config()) == []


def test_every_problem_of_the_start_is_found_in_one_pass(tmp_path, monkeypatch):
    """The start stops at its first problem; an operator setting a project up would meet them one start at a
    time. The checks report all of them, in the order the start would."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.setattr(git_service, "git_version", lambda text=None: None)
    cfg = _config("discord")
    cfg.models.management_model = "claude-typo"
    cfg.tools.sandbox.kind = "docker"
    cfg.tools.sandbox.docker_path = str(tmp_path / "no-such-docker")
    errors = start_errors(tmp_path, cfg)
    assert [error.problem for error in errors] == [
        GIT_MISSING, CLAUDE_UNAVAILABLE, MANAGEMENT_MODEL_INVALID, DOCKER_MISSING, DISCORD_GUILD_UNREACHABLE,
        DISCORD_TOKEN_MISSING]


def test_the_checks_and_the_start_refuse_the_same_thing(tmp_path, monkeypatch):
    """The checks are the functions of the start path: the first problem they report is the error the start
    itself ends with."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = _config()
    cfg.tools.sandbox.kind = "docker"
    cfg.tools.sandbox.docker_path = str(tmp_path / "no-such-docker")
    errors = start_errors(tmp_path, cfg)
    assert [error.problem for error in errors] == [CLAUDE_UNAVAILABLE, DOCKER_MISSING]
    with pytest.raises(SetupError) as refused:
        build_app(tmp_path, InMemoryMessenger(), cfg, serve=True)
    assert str(refused.value) == str(errors[0]) and refused.value.problem == CLAUDE_UNAVAILABLE
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    with pytest.raises(SetupError) as refused:
        build_app(tmp_path, InMemoryMessenger(), cfg, serve=True)
    assert str(refused.value) == str(errors[1]) and refused.value.problem == DOCKER_MISSING


def test_a_check_that_depends_on_a_failed_one_is_left_out(tmp_path, monkeypatch):
    """A model catalog that cannot be read is reported once: the providers and the router are not checked
    against a catalog that does not exist, and the checks that need no catalog still run."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    (tmp_path / ".adw").mkdir()
    (tmp_path / ".adw/models.yaml").write_text("models: [", encoding="utf-8")
    cfg = _config()
    cfg.tools.sandbox.kind = "docker"
    cfg.tools.sandbox.docker_path = str(tmp_path / "no-such-docker")
    errors = start_errors(tmp_path, cfg)
    assert [error.problem for error in errors] == [None, DOCKER_MISSING] and ".adw/models.yaml" in str(errors[0])


def test_claude_through_claude_code_without_the_program_is_a_problem_of_its_own(tmp_path, monkeypatch):
    """With the key-less kind the operator needs no API key: the remedy is to install Claude Code or to name its
    path, not to save a key."""
    monkeypatch.setattr(paths.shutil, "which", lambda name: None)
    monkeypatch.setattr(paths, "bundled_claude_cli", lambda: None)
    cfg = _config()
    cfg.models.providers["anthropic"] = ProviderConfig(kind="claude_code")
    assert [error.problem for error in start_errors(tmp_path, cfg)] == [CLAUDE_CODE_MISSING]
    with pytest.raises(SetupError, match="claude 프로그램을 찾을 수 없습니다") as missing:
        require_management_provider(cfg, set())
    assert missing.value.problem == CLAUDE_CODE_MISSING
    cfg.models.providers["anthropic"].enabled = False  # switched off: not a missing program
    with pytest.raises(SetupError, match="Claude가 준비되지 않았습니다") as disabled:
        require_management_provider(cfg, set())
    assert disabled.value.problem == CLAUDE_UNAVAILABLE
    require_management_provider(cfg, {"anthropic"})


def _with_cli(kind: str, cli_path: str | None, name: str = "anthropic", **kw) -> AdwConfig:
    cfg = _config()
    cfg.models.providers[name] = ProviderConfig(kind=kind, cli_path=cli_path, **kw)
    return cfg


def test_a_cli_path_that_starts_no_program_is_a_start_problem_of_its_own(tmp_path, monkeypatch):
    """Any text in ``cli_path`` used to pass the checks of the start, and the first model call of a run then
    failed with "the claude program was not found on this PC", which sent the operator to install a program
    that was installed. The start names the setting instead, and reports nothing else for the same path."""
    pytest.importorskip("claude_agent_sdk", reason="claude-agent-sdk (the claude-code extra) is not installed")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    written = str(tmp_path / "no-such-folder/claude")
    cfg = _with_cli("claude_code", written)
    errors = start_errors(tmp_path, cfg)
    assert [error.problem for error in errors] == [CLI_PATH_INVALID]
    text = str(errors[0])
    assert "프로바이더 anthropic의 'CLI 경로'" in text and text.endswith("니다.")
    assert written not in text and "no-such-folder" not in text  # what the operator wrote is not shown
    with pytest.raises(SetupError) as refused:
        build_app(tmp_path, InMemoryMessenger(), cfg, serve=True)
    assert str(refused.value) == text and refused.value.problem == CLI_PATH_INVALID
    found = diagnose(refused.value)
    assert found is not None and found.code == CLI_PATH_INVALID
    shown = found.describe(AT_START)
    assert shown["title"] == "CLI 경로가 올바르지 않습니다" and shown["cause"] == text
    assert [action["id"] for action in shown["actions"]] == ["settings_models", RESTART]
    assert build_app(tmp_path, InMemoryMessenger(), cfg, serve=False) is not None  # observing calls no model


@pytest.mark.parametrize("kind, name", [("claude_code", "anthropic"), ("codex", "codex"), ("antigravity", "agy")])
def test_the_cli_path_of_every_cli_kind_is_checked(tmp_path, kind, name):
    cfg = _with_cli(kind, str(tmp_path / "missing"), name)
    with pytest.raises(SetupError, match=f"프로바이더 {name}의 'CLI 경로'") as refused:
        require_cli_paths(cfg)
    assert refused.value.problem == CLI_PATH_INVALID
    cfg.models.providers[name].cli_path = stand_in_program(tmp_path, name)
    require_cli_paths(cfg)


def test_a_folder_or_a_file_that_cannot_be_run_is_no_program(tmp_path):
    """The folder of the program in place of its file is the likely slip: the system refuses to start it."""
    folder = tmp_path / "bin"
    program = Path(stand_in_program(folder, "claude"))
    with pytest.raises(SetupError):
        require_cli_paths(_with_cli("claude_code", str(folder)))
    require_cli_paths(_with_cli("claude_code", str(program)))
    if os.name != "nt":  # Windows knows a program by its extension, not by a permission
        program.chmod(0o644)
        with pytest.raises(SetupError):
            require_cli_paths(_with_cli("claude_code", str(program)))


def test_a_cli_path_is_checked_as_the_program_is_started(tmp_path, monkeypatch):
    """The check reads the path the way the provider starts it: blanks removed, ``~`` as the home directory."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # what ``~`` stands for on Windows
    stand_in_program(tmp_path / ".local/bin", "claude")
    require_cli_paths(_with_cli("claude_code", " ~/.local/bin/claude "))
    with pytest.raises(SetupError):
        require_cli_paths(_with_cli("claude_code", "~/.local/bin/no-such-claude"))


def test_only_a_path_an_enabled_cli_provider_names_is_checked(tmp_path):
    missing = str(tmp_path / "missing")
    require_cli_paths(_config())  # the default providers name no CLI
    for blank in (None, "", "   "):  # an empty field: the program is searched for
        require_cli_paths(_with_cli("claude_code", blank))
    require_cli_paths(_with_cli("claude_code", missing, enabled=False))
    require_cli_paths(_with_cli("anthropic", missing))  # a kind that starts no CLI does not read the setting


class _Cli:
    """Stands for the ``claude`` program: answers every call with one exit code and output."""

    def __init__(self, code: int = 0, output: str = "", error: Exception | None = None) -> None:
        self.code, self.output, self.error = code, output, error
        self.calls: list[list[str]] = []

    async def __call__(self, argv: list[str], timeout: int) -> tuple[int, str]:
        self.calls.append(argv)
        if self.error is not None:
            raise self.error
        return self.code, self.output


def _claude_code(cli_path: str | None = "/opt/claude", **kw) -> AdwConfig:
    cfg = _config()
    cfg.models.providers["anthropic"] = ProviderConfig(kind="claude_code", cli_path=cli_path, **kw)
    return cfg


async def test_a_claude_code_without_a_login_is_warned_about_before_the_first_run():
    cli = _Cli(1, '{"loggedIn": false, "authMethod": "none", "apiProvider": "firstParty"}')
    found = await login_warning(_claude_code(), cli)
    assert found is not None and found.code == CLAUDE_CODE_LOGIN
    assert cli.calls == [["/opt/claude", "auth", "status"]]


@pytest.mark.parametrize("cli", [
    _Cli(0, '{"loggedIn": true, "authMethod": "claude.ai"}'),
    _Cli(0, '{"authMethod": "none"}'),  # the exit code is the verdict the reference documents
    _Cli(1, '{"loggedIn": false, "authMethod": "api_key"}'),
    _Cli(1, "error: unknown command 'auth'"),  # an older CLI without the command
    _Cli(1, '["authMethod", "none"]'),
    _Cli(124, "timed out after 20s"),
    _Cli(error=FileNotFoundError("/opt/claude")),
])
async def test_any_other_answer_of_the_cli_is_no_verdict(cli):
    """A warning that is wrong sends the operator to log in for nothing: only the documented answer of a CLI
    without any credential counts."""
    assert await login_warning(_claude_code(), cli) is None and len(cli.calls) == 1


async def test_the_login_is_asked_only_of_an_enabled_claude_code_provider_with_a_program(monkeypatch):
    cli = _Cli(1, '{"authMethod": "none"}')
    assert await login_warning(_config(), cli) is None  # the default providers use API keys
    assert await login_warning(_claude_code(enabled=False), cli) is None
    monkeypatch.setattr(paths.shutil, "which", lambda name: None)
    monkeypatch.setattr(paths, "bundled_claude_cli", lambda: None)
    assert await login_warning(_claude_code(cli_path=None), cli) is None  # no program: a start problem instead
    assert cli.calls == []
    monkeypatch.setattr(paths, "bundled_claude_cli", lambda: "/sdk/_bundled/claude")
    assert await login_warning(_claude_code(cli_path=None), cli) is not None
    assert cli.calls == [["/sdk/_bundled/claude", "auth", "status"]]  # the program the provider itself runs


def test_the_start_errors_need_no_project_files(tmp_path: Path, monkeypatch):
    """A project that was just opened has no ``.adw`` directory yet: the packaged model catalog is checked."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    assert not (tmp_path / ".adw").exists() and start_errors(tmp_path, _config()) == []

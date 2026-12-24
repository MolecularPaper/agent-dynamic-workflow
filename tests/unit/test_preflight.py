"""Checks before the runtime starts: every problem of the start in one pass, by the checks of the start path
itself, and the warning for a Claude Code that has no login. No real program is run: the CLI is a double."""

from __future__ import annotations

from pathlib import Path

import pytest

import src.gitops.service as git_service
import src.paths as paths
from src.agents.factory import build_app, require_management_provider
from src.config import AdwConfig, ProviderConfig
from src.errors import SetupError
from src.messaging.memory_transport import InMemoryMessenger
from src.preflight import login_warning, start_errors
from src.problems import (
    CLAUDE_CODE_LOGIN,
    CLAUDE_CODE_MISSING,
    CLAUDE_UNAVAILABLE,
    DISCORD_GUILD_UNREACHABLE,
    DISCORD_TOKEN_MISSING,
    DOCKER_MISSING,
    GIT_MISSING,
    MANAGEMENT_MODEL_INVALID,
)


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

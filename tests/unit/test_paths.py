"""Where the CLIs of the login providers are found: the path the operator configured, in the form the system
starts a program from, and the places of this machine that are searched when nothing is configured."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import src.paths as paths
from src.config import ProviderConfig
from tests.conftest import stand_in_program


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    """A home directory without a program, a PATH of one empty directory (``tmp_path / "bin"``) and, as in the
    one-file executable, no CLI inside the claude-agent-sdk package."""
    directory = tmp_path / "home"
    directory.mkdir()
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("HOME", str(directory))
    monkeypatch.setenv("USERPROFILE", str(directory))  # what ``~`` stands for on Windows
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(paths, "bundled_claude_cli", lambda: None)
    return directory


def test_a_configured_path_is_made_a_path_the_system_can_start(home: Path):
    """The Claude Code documentation writes its launcher as ``~/.local/bin/claude``. A provider starts its CLI
    without a shell, so that path reached the system with its ``~`` and every session ended as "the claude
    program was not found on this PC", on a machine that had it."""
    assert Path(paths.configured_cli("~/.local/bin/claude") or "") == home / ".local/bin/claude"
    assert paths.configured_cli("  /opt/claude/bin/claude\t") == "/opt/claude/bin/claude"  # pasted with blanks
    assert paths.configured_cli("/opt/claude/bin/claude") == "/opt/claude/bin/claude"
    for empty in (None, "", "   "):
        assert paths.configured_cli(empty) is None


@pytest.mark.parametrize(("find", "command"), [
    (paths.claude_cli, paths.CLAUDE_COMMAND),
    (paths.codex_cli, paths.CODEX_COMMAND),
    (paths.antigravity_cli, paths.ANTIGRAVITY_COMMAND),
])
def test_every_cli_is_looked_up_from_the_configured_path_first(home: Path, tmp_path: Path, find, command):
    assert find() is None and find("  ") is None  # this machine has none, and blanks configure nothing
    on_path = stand_in_program(tmp_path / "bin", command)
    assert Path(find() or "") == Path(on_path) and Path(find("") or "") == Path(on_path)
    assert Path(find(f" ~/tools/{command} ") or "") == home / "tools" / command  # the operator's path, as it is run


def test_the_launcher_of_the_claude_code_installer_is_found_without_its_directory_on_path(home: Path, tmp_path: Path,
                                                                                          monkeypatch):
    """The installer writes ``~/.local/bin/claude`` and leaves PATH as it is. The one-file executable carries no
    copy of the CLI and looked on PATH alone, so it refused to start on a machine that had Claude Code."""
    provider = ProviderConfig(kind="claude_code")
    assert paths.installed_claude_cli() is None and paths.claude_cli() is None and not provider.available()
    launcher = stand_in_program(home / ".local/bin", paths.CLAUDE_COMMAND)
    assert Path(paths.installed_claude_cli() or "") == Path(launcher)
    assert Path(paths.claude_cli() or "") == Path(launcher) and provider.available()
    on_path = stand_in_program(tmp_path / "bin", paths.CLAUDE_COMMAND)
    assert Path(paths.claude_cli() or "") == Path(on_path)  # what the PATH of the process holds comes first
    monkeypatch.setattr(paths, "bundled_claude_cli", lambda: "/sdk/_bundled/claude")
    assert paths.claude_cli() == "/sdk/_bundled/claude"  # and the copy inside the SDK before that


def test_a_directory_in_place_of_the_launcher_is_no_claude_code(home: Path):
    (home / ".local/bin" / paths.CLAUDE_COMMAND).mkdir(parents=True)
    assert paths.installed_claude_cli() is None and paths.claude_cli() is None


def test_a_program_is_what_the_system_can_start(tmp_path: Path):
    program = Path(stand_in_program(tmp_path / "tools", "claude"))
    assert Path(paths.program_at(str(program)) or "") == program
    assert paths.program_at(str(tmp_path / "tools")) is None  # the folder of the program
    assert paths.program_at(str(tmp_path / "tools/no-such-claude")) is None
    assert paths.program_at("no-such-command-on-this-path") is None  # a bare name is looked up on PATH
    if os.name != "nt":  # Windows knows a program by its extension, not by a permission
        program.chmod(0o644)
        assert paths.program_at(str(program)) is None


def test_on_windows_the_exe_of_a_path_may_be_left_out(home: Path, tmp_path: Path, monkeypatch):
    """Windows starts ``C:\\tools\\claude.exe`` from a path written without the extension. Python finds that
    file itself only from 3.12, so the same setting passed the start checks on one version and not on another."""
    for folder in (tmp_path / "tools", home / ".local/bin"):
        folder.mkdir(parents=True)
        (folder / "claude.exe").write_bytes(b"")
        (folder / "claude.exe").chmod(0o755)
    written = str(tmp_path / "tools/claude")
    if os.name != "nt":
        assert paths.program_at(written) is None and paths.installed_claude_cli() is None
    with monkeypatch.context() as windows:
        windows.setattr(paths.os, "name", "nt")
        found, launcher = paths.program_at(written), paths.installed_claude_cli()
    assert Path(found or "") == tmp_path / "tools/claude.exe"
    assert Path(launcher or "") == home / ".local/bin/claude.exe"  # where the installer puts it on Windows

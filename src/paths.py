"""Locations outside the project: the operator's ADW directory and the CLIs the providers run."""

from __future__ import annotations

import importlib.util
import os
import shutil
from pathlib import Path

CLAUDE_COMMAND = "claude"  # the Claude Code CLI as found on PATH
CODEX_COMMAND = "codex"  # the Codex CLI as found on PATH
ANTIGRAVITY_COMMAND = "agy"  # the Antigravity CLI as found on PATH
_HOME_ENV = "ADW_HOME"  # environment variable that names the operator's ADW directory
_DEFAULT_HOME = "~/.adw"
_CODEX_DIR = "codex"  # directory of the ADW directory the Codex CLI is started in
_ANTIGRAVITY_DIR = "antigravity"  # directory of the ADW directory that holds the sessions of the Antigravity CLI
_CLAUDE_SDK = "claude_agent_sdk"  # the package of the 'claude-code' extra
_BUNDLED_DIR = "_bundled"  # directory of that package that holds its CLI
_CLAUDE_BINARIES = (CLAUDE_COMMAND, f"{CLAUDE_COMMAND}.exe")  # file names of that CLI


def adw_home() -> Path:
    """The operator's ADW directory (``$ADW_HOME``, default ``~/.adw``): secrets, ledger, the desktop state,
    the directories the Codex CLI and the Antigravity CLI are started in."""
    return Path(os.environ.get(_HOME_ENV, _DEFAULT_HOME)).expanduser()


def bundled_claude_cli() -> str | None:
    """The Claude Code CLI that ships inside claude-agent-sdk (the 'claude-code' extra), or None."""
    try:
        spec = importlib.util.find_spec(_CLAUDE_SDK)
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    for root in spec.submodule_search_locations:
        for name in _CLAUDE_BINARIES:
            path = Path(root) / _BUNDLED_DIR / name
            if path.is_file():
                return str(path)
    return None


def claude_cli(configured: str | None = None) -> str | None:
    """The Claude Code CLI the ``claude_code`` provider runs, or None when this machine has none: the
    ``configured`` path, else the copy claude-agent-sdk ships (the SDK runs it before one on PATH; a service's
    PATH often lacks ~/.local/bin), else ``claude`` on PATH."""
    return configured or bundled_claude_cli() or shutil.which(CLAUDE_COMMAND)


def codex_cli(configured: str | None = None) -> str | None:
    """The Codex CLI the ``codex`` provider runs, or None when this machine has none: the ``configured`` path,
    else ``codex`` on PATH."""
    return configured or shutil.which(CODEX_COMMAND)


def codex_working_dir() -> Path:
    """The directory the ``codex`` provider starts the Codex CLI in. It lies in the operator's ADW directory
    because the CLI reads the settings of the directory it runs in and of those above it, and the directory
    for temporary files is one every account of the machine can write to."""
    return adw_home() / _CODEX_DIR


def antigravity_cli(configured: str | None = None) -> str | None:
    """The Antigravity CLI the ``antigravity`` provider runs, or None when this machine has none: the
    ``configured`` path, else ``agy`` on PATH."""
    return configured or shutil.which(ANTIGRAVITY_COMMAND)


def antigravity_working_dir() -> Path:
    """The directory the ``antigravity`` provider creates the directories of its sessions in and runs the
    commands of the Antigravity CLI in. It lies in the operator's ADW directory for the reason given for
    ``codex_working_dir``: the CLI reads the settings and the agents of the directory it runs in."""
    return adw_home() / _ANTIGRAVITY_DIR

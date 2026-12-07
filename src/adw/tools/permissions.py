"""Role → tool set. Only Workers receive write-capable tools."""

from __future__ import annotations

from pathlib import Path

from adw.config import ToolsConfig
from adw.domain.org import Role
from adw.gitops.service import GitService
from adw.tools.base import Tool, ToolAudit, ToolBox
from adw.tools.fs import fs_tools
from adw.tools.gitread import gitread_tools
from adw.tools.shell import CommandRunner, run_argv, shell_tools

READ_ONLY_ROLES = frozenset({Role.DIRECTOR, Role.HR, Role.DIVISION, Role.MANAGER, Role.PLANNER, Role.LEADER})
_COMMAND_TIMEOUT: int = ToolsConfig.model_fields["command_timeout"].default  # the default of tools.command_timeout


def toolbox_for(role: Role, agent: str, *, git: GitService, run: str, base_branch: str,
                worktree: Path | None = None, allowed_commands: list[str] | None = None,
                command_timeout: int = _COMMAND_TIMEOUT, audit: ToolAudit | None = None,
                command_runner: CommandRunner = run_argv) -> ToolBox:
    tools: list[Tool] = []
    if role in READ_ONLY_ROLES:
        tools += gitread_tools(git, run, base_branch)
    elif role == Role.WORKER:
        if worktree is None:
            raise ValueError("workers need a worktree")
        tools += fs_tools(worktree, writable=True, git=git)
        tools += shell_tools(worktree, allowed_commands or [], command_timeout, command_runner)
    else:  # pragma: no cover - exhaustive
        raise ValueError(f"unknown role {role}")
    return ToolBox(agent, tools, audit, run=run)

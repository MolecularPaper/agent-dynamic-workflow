"""Allow-listed command execution inside a Worker worktree (no shell, argv only)."""

from __future__ import annotations

import asyncio
import os
import shlex
from pathlib import Path

from adw.tools.base import Tool, ToolDenied, schema

_FORBIDDEN_CHARS = set(";|&$`<>\n")
_SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


def _is_allowed(argv: list[str], allowed: list[str]) -> bool:
    for entry in allowed:
        prefix = shlex.split(entry)
        if argv[: len(prefix)] == prefix:
            return True
    return False


def scrubbed_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not any(h in k.upper() for h in _SECRET_HINTS)}


async def run_argv(argv: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=str(cwd), env=scrubbed_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        return 124, f"timed out after {timeout}s"
    return proc.returncode or 0, out.decode("utf-8", "replace")


def shell_tools(root: Path, allowed: list[str], timeout: int) -> list[Tool]:
    async def run_command(command: str) -> str:
        if any(c in _FORBIDDEN_CHARS for c in command):
            raise ToolDenied("shell operators are not allowed; pass a single command")
        argv = shlex.split(command)
        if not argv or not _is_allowed(argv, allowed):
            raise ToolDenied(f"command not in the allow-list: {allowed}")
        code, output = await run_argv(argv, root, timeout)
        return f"exit code {code}\n{output}"

    return [Tool("run_command", f"Run an allow-listed command in the repository root. Allowed prefixes: {allowed}",
                 schema({"command": {"type": "string"}}), run_command, writes=True)]

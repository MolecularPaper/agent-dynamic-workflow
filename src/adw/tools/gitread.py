"""Read-only git tools for reviewers (Director, Division, HR, Manager, Planner, Leader).

Refs are restricted to the run's branches and the user's base branch so a
reviewer cannot be steered into reading unrelated history or passing options.
"""

from __future__ import annotations

import functools
import re
from typing import Any

from adw.gitops import naming
from adw.gitops.service import GitError, GitService
from adw.tools.base import MAX_LISTED_FILES, NO_FILES, NO_MATCHES, Tool, ToolDenied, schema

_SAFE_REF = re.compile(r"^[A-Za-z0-9._/@^~-]+$")
_REVISION_SUFFIX = re.compile(r"[\^~@]")  # where a ref's name ends and a suffix such as ``^``, ``~2`` or ``@{1}`` begins
_COMMIT_ID = re.compile(r"[0-9a-f]{7,40}")  # an abbreviated or full commit id
_NO_CHANGES = "(no changes)"


def gitread_tools(git: GitService, run: str, base_branch: str) -> list[Tool]:
    allowed_prefix = naming.run_prefix(run)

    def check(ref: str) -> str:
        if not ref or ref.startswith("-") or not _SAFE_REF.match(ref) or ".." in ref:
            raise ToolDenied(f"invalid ref {ref!r}")
        stem = _REVISION_SUFFIX.split(ref, maxsplit=1)[0]
        if not (stem.startswith(allowed_prefix) or stem == base_branch or _COMMIT_ID.fullmatch(stem)):
            raise ToolDenied(f"ref {ref!r} is outside this run")
        return ref

    async def view_diff(base: str, head: str, path: str = "", stat_only: bool = False) -> str:
        return await git.diff(check(base), check(head), path or None, stat=stat_only) or _NO_CHANGES

    async def read_file_at(ref: str, path: str) -> str:
        content = await git.read_file(check(ref), path)
        return content if content is not None else f"error: {path} not found at {ref}"

    async def list_files_at(ref: str, pattern: str = "") -> str:
        files = await git.list_files(check(ref))
        if pattern:
            files = [f for f in files if re.search(pattern, f)]
        return "\n".join(files[:MAX_LISTED_FILES]) or NO_FILES

    async def grep_at(ref: str, pattern: str) -> str:
        return await git.grep(check(ref), pattern) or NO_MATCHES

    async def git_log(ref: str, since: str = "") -> str:
        rng = f"{check(since)}..{check(ref)}" if since else check(ref)
        return await git.log(rng)

    def safe(func: Any) -> Any:
        """Git failures (e.g. a ref that does not exist) and invalid regexes (e.g. a glob such as
        ``*.py``) become tool errors the model can correct."""
        @functools.wraps(func)
        async def wrapper(**kwargs):
            try:
                return await func(**kwargs)
            except (GitError, re.error) as exc:
                return f"error: {exc}"
        return wrapper

    view_diff, read_file_at, list_files_at, grep_at, git_log = (
        safe(view_diff), safe(read_file_at), safe(list_files_at), safe(grep_at), safe(git_log)
    )

    return [
        Tool("view_diff", "Show the diff introduced by `head` relative to its merge-base with `base`.",
             schema({"base": {"type": "string"}, "head": {"type": "string"}, "path": {"type": "string"},
                     "stat_only": {"type": "boolean"}}, ["base", "head"]), view_diff),
        Tool("read_file_at", "Read a file as it exists at a git ref.",
             schema({"ref": {"type": "string"}, "path": {"type": "string"}}), read_file_at),
        Tool("list_files_at", "List files at a git ref, optionally filtered by a regex.",
             schema({"ref": {"type": "string"}, "pattern": {"type": "string"}}, ["ref"]), list_files_at),
        Tool("grep_at", "Search file contents at a git ref.",
             schema({"ref": {"type": "string"}, "pattern": {"type": "string"}}), grep_at),
        Tool("git_log", "Show commit log of `ref` (optionally only commits after `since`).",
             schema({"ref": {"type": "string"}, "since": {"type": "string"}}, ["ref"]), git_log),
    ]

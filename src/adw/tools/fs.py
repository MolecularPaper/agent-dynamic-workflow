"""Filesystem tools confined to one Worker worktree."""

from __future__ import annotations

import asyncio
import fnmatch
import os
import re
from pathlib import Path

from adw.project import RUNTIME_OWNED_PATHS
from adw.tools import pictures
from adw.tools.base import MAX_LISTED_FILES, NO_FILES, NO_MATCHES, Tool, ToolDenied, schema

WRITE_FILE = "write_file"  # names of the tools that change a file of the worktree
EDIT_FILE = "edit_file"
DELETE_FILE = "delete_file"
REVERT_FILE = "revert_file"
_GIT_DIR = ".git"
_GIT_SHORT_NAME = "git~"  # start of the 8.3 name Windows gives the directory (``GIT~1``)
_READ_LIMIT = 400  # lines ``read_file`` returns unless the caller asks for another number
_GREP_LIMIT = 500  # matches after which ``grep`` stops reading further files
_EMPTY_FILE = "(empty file)"


def _is_git_dir(name: str) -> bool:
    """`.git` as case-insensitive filesystems and Windows path normalization see it
    (`.GIT`, `.git.`, `.git `, the 8.3 name `GIT~1`)."""
    folded = name.casefold().rstrip(". ")
    return folded == _GIT_DIR or folded.startswith(_GIT_SHORT_NAME)


def _missing(path: str) -> str:
    """The answer of a file tool asked about a file that is not there."""
    return f"error: {path} does not exist"


class Sandbox:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def resolve(self, rel: str, write: bool = False) -> Path:
        if not rel or Path(rel).is_absolute():
            raise ToolDenied("paths must be relative to the repository root")
        target = (self.root / rel).resolve()
        if target != self.root and self.root not in target.parents:
            raise ToolDenied(f"path escapes the worktree: {rel}")
        relative = target.relative_to(self.root)
        if relative.parts and _is_git_dir(relative.parts[0]):
            raise ToolDenied(".git is not accessible")
        if write and relative.as_posix().casefold() in {p.casefold() for p in RUNTIME_OWNED_PATHS}:
            raise ToolDenied(f"{relative.as_posix()} is maintained by the runtime; propose organization "
                             "changes through your Leader instead")
        return target

    def iter_files(self) -> list[tuple[str, Path]]:
        """Regular files under the root (no symlinks, no top-level .git), sorted by path. os.walk with one
        scandir per directory instead of rglob + two stats per entry: a 20k-file tree takes ~140 ms instead
        of ~380 ms, and the callers run it in a thread so the event loop stays free."""
        out: list[tuple[str, Path]] = []
        root = str(self.root)
        for dirpath, dirnames, _filenames in os.walk(root):
            if dirpath == root:
                dirnames[:] = [d for d in dirnames if not _is_git_dir(d)]
            with os.scandir(dirpath) as entries:
                for entry in entries:
                    if entry.is_file(follow_symlinks=False):
                        out.append((os.path.relpath(entry.path, root).replace(os.sep, "/"), Path(entry.path)))
        out.sort(key=lambda item: item[0])
        return out


def fs_tools(root: Path, writable: bool) -> list[Tool]:
    box = Sandbox(root)

    async def read_file(path: str, offset: int = 0, limit: int = _READ_LIMIT) -> str:
        f = box.resolve(path)
        if not f.is_file():
            return _missing(path)
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        chunk = lines[offset: offset + limit]
        return "\n".join(f"{i + offset + 1:>5}| {line}" for i, line in enumerate(chunk)) or _EMPTY_FILE

    async def list_files(pattern: str = "*") -> str:
        files = await asyncio.to_thread(box.iter_files)
        names = [rel for rel, _ in files if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(Path(rel).name, pattern)]
        return "\n".join(names[:MAX_LISTED_FILES]) or NO_FILES

    async def grep(pattern: str, glob: str = "*") -> str:
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            return f"error: invalid regex: {exc}"

        def search() -> list[str]:
            hits: list[str] = []
            for rel, p in box.iter_files():
                if not (fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(p.name, glob)):
                    continue
                try:
                    for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                        if rx.search(line):
                            hits.append(f"{rel}:{n}: {line}")
                except UnicodeDecodeError:
                    continue
                if len(hits) > _GREP_LIMIT:
                    break
            return hits

        return "\n".join(await asyncio.to_thread(search)) or NO_MATCHES

    async def view_image(path: str) -> str:
        try:
            f = box.resolve(path)
        except ToolDenied as exc:
            # Workers rendered to /tmp, were told "paths must be relative", and submitted without having looked.
            return (f"error: {exc}. This tool reads files inside the repository only: have the program write the "
                    "picture there (for example `build/shot.ppm`) and pass that relative path.")
        if not f.is_file():
            return _missing(path)
        return await asyncio.to_thread(pictures.view, f, path)

    async def write_file(path: str, content: str) -> str:
        f = box.resolve(path, write=True)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
        return f"wrote {path} ({len(content)} chars)"

    async def edit_file(path: str, old: str, new: str) -> str:
        f = box.resolve(path, write=True)
        if not f.is_file():
            return _missing(path)
        text = f.read_text(encoding="utf-8")
        count = text.count(old)
        if count != 1:
            return f"error: `old` must match exactly once (matched {count} times)"
        f.write_text(text.replace(old, new, 1), encoding="utf-8")
        return f"edited {path}"

    async def delete_file(path: str) -> str:
        f = box.resolve(path, write=True)
        if not f.is_file():
            return _missing(path)
        f.unlink()
        return f"deleted {path}"

    async def revert_file(path: str) -> str:
        """Undo this task's change to one file: back to the committed version, or gone when it is new."""
        f = box.resolve(path, write=True)
        rel = f.relative_to(box.root).as_posix()

        async def git(*args: str) -> tuple[int, str]:
            proc = await asyncio.create_subprocess_exec(
                "git", *args, cwd=str(box.root), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await proc.communicate()
            return proc.returncode or 0, out.decode("utf-8", "replace").strip()

        tracked, _ = await git("cat-file", "-e", f"HEAD:{rel}")
        if tracked == 0:
            code, out = await git("checkout", "HEAD", "--", rel)
            return f"reverted {path} to the committed version" if code == 0 else f"error: {out}"
        if not f.exists():
            return _missing(path)
        await git("rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", rel)
        f.unlink()
        return f"removed {path} (it was new in this task)"

    tools = [
        Tool("read_file", "Read a text file of the repository with line numbers.",
             schema({"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, ["path"]),
             read_file),
        Tool("list_files", "List repository files matching a glob pattern (e.g. 'src/*.py').",
             schema({"pattern": {"type": "string"}}, []), list_files),
        Tool("grep", "Search repository files with a regular expression.",
             schema({"pattern": {"type": "string"}, "glob": {"type": "string"}}, ["pattern"]), grep),
        Tool("view_image", "Look at an image file of the repository (PPM, PNG, JPEG, GIF, WebP), such as a picture "
                           "your program rendered. You get the picture itself and a description: its size, its colours "
                           "and where they are. Use it whenever the work is about what appears on a screen: a picture "
                           "that is not blank is not thereby the right picture.",
             schema({"path": {"type": "string"}}), view_image),
    ]
    if writable:
        tools += [
            Tool(WRITE_FILE, "Create or overwrite a file with the full new content.",
                 schema({"path": {"type": "string"}, "content": {"type": "string"}}), write_file, writes=True),
            Tool(EDIT_FILE, "Replace exactly one occurrence of `old` with `new` in a file.",
                 schema({"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}}),
                 edit_file, writes=True),
            Tool(DELETE_FILE, "Delete a file.", schema({"path": {"type": "string"}}), delete_file, writes=True),
            Tool(REVERT_FILE, "Undo your change to one file: restore the committed version, or remove the file "
                                "when you created it. Use it for files outside the paths of your task.",
                 schema({"path": {"type": "string"}}), revert_file, writes=True),
        ]
    return tools

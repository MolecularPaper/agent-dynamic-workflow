"""Path ownership: the paths the parts of a plan declare and the paths a Worker may change for a task."""

from __future__ import annotations

from typing import Any

from adw.domain.envelope import MsgType
from adw.domain.work import WORK_TASK, RunView, task_kind
from adw.project import GIT_DIR, RUNTIME_OWNED_PATHS

_GLOB_SUFFIXES = ("/**", "/*")  # endings that say "everything under this directory"
_WHOLE_REPOSITORY = (".", "*", "**")  # declared paths that name no file or directory in particular
_WILDCARDS = ("*", "?")  # characters a declared path must not contain


def normalize_path(path: str) -> str:
    """A declared path as a repository-relative prefix: no leading ``./`` or ``/``, no trailing ``/`` or glob."""
    value = path.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    for marker in _GLOB_SUFFIXES:
        if value.endswith(marker):
            value = value[: -len(marker)]
    return value.strip("/")


def _path_problem(path: str) -> str | None:
    """Why ``path`` cannot be a declared path (None: it can)."""
    value = normalize_path(path)
    if not value or value in _WHOLE_REPOSITORY:
        return f"path {path!r} is the whole repository; name the files or directories that change"
    if value.startswith("/") or ".." in value.split("/") or any(c in value for c in _WILDCARDS):
        return f"path {path!r} must be a repository-relative file or directory without '..' or wildcards"
    return None


def paths_overlap(a: str, b: str) -> bool:
    """True when one path is the other or a directory above it."""
    x, y = normalize_path(a), normalize_path(b)
    return x == y or x.startswith(y + "/") or y.startswith(x + "/")


def shared_paths(a: list[str], b: list[str]) -> list[str]:
    return sorted({normalize_path(p) for p in a for q in b if paths_overlap(p, q)}
                  | {normalize_path(q) for p in a for q in b if paths_overlap(p, q)})


def owns(paths: list[str], changed: str) -> bool:
    """True when ``changed`` (a file) lies under one of the declared ``paths``."""
    return any(paths_overlap(p, changed) and len(normalize_path(p)) <= len(normalize_path(changed)) for p in paths)


def ownership_problem(parts: dict[str, tuple[list[str], list[str]]], kind: str) -> str | None:
    """Check the parts of one plan (id -> (paths, depends_on)): every part declares its paths, and two parts
    that share a path are ordered by a (transitive) dependency, so that the later one starts from the
    earlier one's merged result instead of editing the same file in parallel. Returns the correction the
    model gets back, or None. A plan with a single part needs no paths."""
    if len(parts) < 2:
        for key, (paths, _) in parts.items():
            for path in paths:
                problem = _path_problem(path)
                if problem:
                    return f"{kind} {key}: {problem}"
        return None
    for key, (paths, _) in parts.items():
        if not paths:
            return (f"{kind} {key} declares no paths: with several {kind}s in one plan each must list the files "
                    "or directories it creates or changes")
        for path in paths:
            problem = _path_problem(path)
            if problem:
                return f"{kind} {key}: {problem}"
    after: dict[str, set[str]] = {}

    def closure(node: str, seen: set[str]) -> set[str]:
        if node in after:
            return after[node]
        out: set[str] = set()
        for dep in parts[node][1]:
            if dep in parts and dep not in seen:
                out |= {dep} | closure(dep, seen | {node})
        after[node] = out
        return out

    keys = list(parts)
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            shared = shared_paths(parts[a][0], parts[b][0])
            if shared and a not in closure(b, set()) and b not in closure(a, set()):
                return (f"{kind}s {a} and {b} both change {shared}: give them separate paths, merge them into "
                        f"one {kind}, or make one depend on the other (depends_on) so it starts from the other's "
                        "merged result")
    return None


def usable_paths(paths: Any) -> list[str]:
    """Paths a reviewer or an arbiter added to a task (``add_paths``), as the scope check can use them: relative,
    inside the repository, not the runtime's own files. What is none of that is left out."""
    out: list[str] = []
    for raw in paths if isinstance(paths, list) else []:
        path = str(raw).strip().strip("`").rstrip("/")
        while path.startswith("./"):
            path = path[2:]
        parts = path.split("/")
        if (not path or path.startswith("/") or ".." in parts or parts[0] == GIT_DIR
                or path in RUNTIME_OWNED_PATHS):
            continue
        if path not in out:
            out.append(path)
    return out


def task_paths(view: RunView, work_item: str) -> list[str]:
    """The paths a Worker may change for a task now: those of the task as it was last issued, and every path a
    reviewer or an arbiter has added since (``add_paths`` of a REVIEW). ``[]`` for a task without paths: nothing
    is enforced for it, and adding paths must not start to.

    In the third test run a task named one file as its paths and, in its contracts, an assertion to add to
    another. The Worker fixed the first and reported that it could not touch the second. Its Leader rejected
    that, the Manager ruled twice with "binding instructions" to edit the second file ("there is no technical
    restriction"), and each time the runtime refused the change the ruling demanded: a ruling could say what to
    do and could not make it possible."""
    task = view.last(MsgType.TASK, work_item=work_item)
    if task is None or task_kind(task) != WORK_TASK:
        return []
    paths = [str(p) for p in task.payload.get("paths") or []]
    if not paths:
        return []
    for e in view.for_item(work_item):
        if e.type == MsgType.REVIEW:
            paths += [p for p in usable_paths(e.payload.get("add_paths")) if p not in paths]
    return paths

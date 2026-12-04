"""Dependency graph validation for work orders."""

from __future__ import annotations

_VISITING = 1  # states of a node during the cycle search of ``validate_dag``
_VISITED = 2
_CONTRACT_SEPARATOR = "\n\n"  # between the contracts of two levels
_GLOB_SUFFIXES = ("/**", "/*")  # endings that say "everything under this directory"
_WHOLE_REPOSITORY = (".", "*", "**")  # declared paths that name no file or directory in particular
_WILDCARDS = ("*", "?")  # characters a declared path must not contain


def validate_dag(nodes: dict[str, list[str]]) -> str | None:
    """Return an error message when ``nodes`` (id -> depends_on) is not a valid DAG."""
    for node, deps in nodes.items():
        for dep in deps:
            if dep not in nodes:
                return f"{node} depends on unknown item {dep}"
            if dep == node:
                return f"{node} depends on itself"
    state: dict[str, int] = {}

    def visit(n: str, path: list[str]) -> str | None:
        if state.get(n) == _VISITING:
            return "cycle: " + " -> ".join([*path, n])
        if state.get(n) == _VISITED:
            return None
        state[n] = _VISITING
        for d in nodes[n]:
            err = visit(d, [*path, n])
            if err:
                return err
        state[n] = _VISITED
        return None

    for n in nodes:
        err = visit(n, [])
        if err:
            return err
    return None


def ready(nodes: dict[str, list[str]], done: set[str], issued: set[str]) -> list[str]:
    """Nodes not yet issued whose dependencies are all done, in declaration order."""
    return [n for n, deps in nodes.items() if n not in issued and all(d in done for d in deps)]


def join_contracts(*parts: object) -> str:
    """The contracts of the levels above followed by this level's own, each once. A plan's contracts are what its
    own parts share; what the level above agreed on (between departments, between teams) binds them as well."""
    out: list[str] = []
    for part in parts:
        text = str(part or "").strip()
        if text and text not in out:
            out.append(text)
    return _CONTRACT_SEPARATOR.join(out)


# ---------------------------------------------------------------------------- path ownership
def normalize_path(path: str) -> str:
    """A declared path as a repository-relative prefix: no leading ``./`` or ``/``, no trailing ``/`` or glob."""
    value = path.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    for marker in _GLOB_SUFFIXES:
        if value.endswith(marker):
            value = value[: -len(marker)]
    return value.strip("/")


def path_problem(path: str) -> str | None:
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
                problem = path_problem(path)
                if problem:
                    return f"{kind} {key}: {problem}"
        return None
    for key, (paths, _) in parts.items():
        if not paths:
            return (f"{kind} {key} declares no paths: with several {kind}s in one plan each must list the files "
                    "or directories it creates or changes")
        for path in paths:
            problem = path_problem(path)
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

"""Dependency graph validation for work orders."""

from __future__ import annotations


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
        if state.get(n) == 1:
            return "cycle: " + " -> ".join([*path, n])
        if state.get(n) == 2:
            return None
        state[n] = 1
        for d in nodes[n]:
            err = visit(d, [*path, n])
            if err:
                return err
        state[n] = 2
        return None

    for n in nodes:
        err = visit(n, [])
        if err:
            return err
    return None


def ready(nodes: dict[str, list[str]], done: set[str], issued: set[str]) -> list[str]:
    """Nodes not yet issued whose dependencies are all done, in declaration order."""
    return [n for n, deps in nodes.items() if n not in issued and all(d in done for d in deps)]

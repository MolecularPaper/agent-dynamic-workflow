"""The dependency graph of the parts of a plan: its validation, the parts that can be issued next, and the
contracts a level hands down to them.
"""

from __future__ import annotations

_VISITING = 1  # states of a node during the cycle search of ``validate_dag``
_VISITED = 2
_CONTRACT_SEPARATOR = "\n\n"  # between the contracts of two levels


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

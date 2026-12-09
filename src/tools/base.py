"""Tool abstraction shared by all providers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from src.llm.base import ToolSpec, keep_pictures

MAX_TOOL_OUTPUT = 20_000
MAX_LISTED_FILES = 1000  # paths a tool that lists files returns at most
NO_FILES = "(no files)"  # the answer of a tool that lists files when none matches
NO_MATCHES = "(no matches)"  # the answer of a tool that searches file contents when nothing matches
_PATH_ARG = "path"  # the argument that names the target of a file tool
_COMMAND_ARG = "command"  # the argument that holds the command line of a command tool
_COMMAND_MAX = 300  # characters of a command line kept in ``ToolBox.commands``
_OUTCOME_MAX = 80  # characters of the first output line kept as a command's outcome


class ToolDenied(PermissionError):
    pass


@dataclass
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    func: Callable[..., Awaitable[str]]
    writes: bool = False
    recorded: bool = False  # its calls and how they ended are kept for the reviewer (``ToolBox.commands``)

    def spec(self) -> ToolSpec:
        return ToolSpec(self.name, self.description, self.schema)


def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or list(properties),
            "additionalProperties": False}


def truncate(text: str, limit: int = MAX_TOOL_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[truncated {len(text) - limit} characters]"


AuditSink = Callable[[str, str, str, str | None], None]  # (agent, tool, target, run)


@dataclass
class ToolAudit:
    """Records every write-capable tool call (used to prove only Workers write files). ``sink`` also receives
    each call with its run, for the trace files."""

    entries: list[tuple[str, str, str]] = field(default_factory=list)  # (agent, tool, target)
    sink: AuditSink | None = None

    def record(self, agent: str, tool: str, target: str, run: str | None = None) -> None:
        self.entries.append((agent, tool, target))
        if self.sink is not None:
            self.sink(agent, tool, target, run)


class ToolBox:
    def __init__(self, agent: str, tools: list[Tool], audit: ToolAudit | None = None, run: str | None = None):
        self.agent = agent
        self._tools = {t.name: t for t in tools}
        self.audit = audit
        self.run = run
        # Every call of a ``recorded`` tool (the Worker's commands) in this turn, with how it ended: what the
        # reviewer is shown next to the Worker's own account of what it ran.
        self.commands: list[dict[str, str]] = []

    def specs(self) -> list[ToolSpec]:
        return [t.spec() for t in self._tools.values()]

    def names(self) -> list[str]:
        return list(self._tools)

    async def call(self, name: str, args: dict[str, Any]) -> str:
        tool = self._tools.get(name)
        if tool is None:
            raise ToolDenied(f"tool {name!r} is not available to {self.agent}")
        if not isinstance(args, dict):  # a provider returned a JSON array or string as the arguments
            raise ValueError(f"tool {name!r} arguments must be a JSON object, not {type(args).__name__}")
        if tool.writes and self.audit is not None:
            self.audit.record(self.agent, name, str(args.get(_PATH_ARG, args.get(_COMMAND_ARG, ""))), self.run)
        if not tool.recorded:
            result = await tool.func(**args)
            return keep_pictures(result, truncate(result))
        asked = str(args.get(_COMMAND_ARG, ""))[:_COMMAND_MAX]
        try:
            result = await tool.func(**args)
        except ToolDenied as exc:
            self.commands.append({"command": asked, "outcome": f"refused, not run: {str(exc).split(':')[0]}"})
            raise
        except Exception as exc:
            self.commands.append({"command": asked, "outcome": f"not run: {type(exc).__name__}"})
            raise
        self.commands.append({"command": asked, "outcome": (str(result).splitlines() or [""])[0][:_OUTCOME_MAX]})
        return keep_pictures(result, truncate(result))

"""Prompt assembly helpers shared by the runtime and the role handlers."""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

from adw.domain.org import Role

ROLE_PROMPT = {
    Role.DIRECTOR: "director.md", Role.HR: "hr.md", Role.DIVISION: "division.md", Role.MANAGER: "manager.md",
    Role.PLANNER: "planner.md", Role.LEADER: "leader.md", Role.WORKER: "worker.md",
}
COMMON_PROMPT = "common.md"  # the prompt file every role gets before its own
RULES_FILE_CHARS = 6000  # per rule file quoted in the prompt
RULES_TOTAL_CHARS = 24000  # all rule files together (~6k tokens); the rest is listed by name
_PROMPTS_PACKAGE = "adw.agents.prompts"  # package that holds the prompt files
_JSON_INDENT = 2  # spaces per level of a section body written as JSON


def prompt_text(name: str) -> str:
    return resources.files(_PROMPTS_PACKAGE).joinpath(name).read_text(encoding="utf-8")


def render(title: str, sections: list[tuple[str, Any]]) -> str:
    """Join ``## head`` sections, skipping empty ones and dumping non-string bodies as JSON."""
    parts = [title]
    for head, body in sections:
        if body in (None, "", [], {}):
            continue
        if not isinstance(body, str):
            body = json.dumps(body, ensure_ascii=False, indent=_JSON_INDENT, default=str)
        parts.append(f"## {head}\n{body}")
    return "\n\n".join(parts)

"""Per-turn trace files: what every agent was asked, answered and called (``logging.trace_dir``).

One JSONL file per run and agent, ``<trace_dir>/<run>/<address>.jsonl``, with one record per event::

    turn_start   model, provider, effort, system_sha256, system_chars, prompt, tools, loop
    completion   step, text, tool_calls, stop_reason, model, usage, usd, latency_ms   (turn-loop providers)
    tool_result  step, call_id, name, arguments, result, is_error, latency_ms
    retry        provider, attempt, delay_s, error
    turn_end     outcome (one of the ``OUTCOME_*`` values), usage, usd, error, elapsed_ms
    audit        tool, target                                                       (write-capable tool calls)

What is never written: environment variables, provider objects or headers, whole request objects, the system
prompt (only its hash and length: it is the same text for every turn of a role). Tool results arrive already
capped (``tools/base.py``) and command output already env-scrubbed; the writer's ``redact`` callback replaces
the values of secret-named variables in every line as a second line of defence. A write failure is logged
once per file and never reaches the agent. ``delete_run`` removes the directory of a run the operator deletes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.clock import utc_now
from src.domain.envelope import SAFE_RUN_ID, Usage
from src.llm.base import Completion

log = logging.getLogger(__name__)

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_SUFFIX = ".jsonl"  # of the file of one agent
_DIR_MODE = 0o700  # of the directory of a run: prompts and tool results are the operator's alone
_DIGEST_CHARS = 16  # hex characters of the system prompt's hash a record carries
_KIND = "k"  # the key of a record that says which event it is; its values:
_TURN_START = "turn_start"
_COMPLETION = "completion"
_TOOL_RESULT = "tool_result"
_RETRY = "retry"
_TURN_END = "turn_end"
_AUDIT = "audit"
# ``outcome`` of a turn_end record
OUTCOME_SUBMITTED = "submitted"
OUTCOME_ERROR = "error"
OUTCOME_USAGE_LIMIT = "usage_limit"
OUTCOME_PROVIDER_UNAVAILABLE = "provider_unavailable"
OUTCOME_PROVIDER_EXHAUSTED = "provider_exhausted"
OUTCOME_TURN_LIMIT = "turn_limit"


def system_digest(system: str) -> str:
    return hashlib.sha256(system.encode("utf-8")).hexdigest()[:_DIGEST_CHARS]


class TraceWriter:
    def __init__(self, root: Path, *, redact: Callable[[str], str] | None = None) -> None:
        self.root = Path(root)
        self._redact = redact
        self._warned: set[Path] = set()

    def turn(self, run: str | None, agent: str, **fields: Any) -> TurnTrace:
        """A turn's trace; a turn outside a run (no run id in the metadata) traces nothing."""
        if not run or not SAFE_RUN_ID.fullmatch(run):
            return NULL_TURN
        return TurnTrace(self, run, agent, fields)

    def audit(self, run: str, agent: str, tool: str, target: str) -> None:
        """Record a call of a write-capable tool: which tool, and the path or command it was given."""
        self.write(run, agent, {_KIND: _AUDIT, "tool": tool, "target": target})

    def run_dir(self, run: str) -> Path | None:
        """The directory that holds the trace files of ``run``; None for an id that is not a safe file name,
        which is never traced."""
        return self.root / run if SAFE_RUN_ID.fullmatch(run) else None

    def delete_run(self, run: str) -> None:
        """Remove the trace files of ``run``. Raises ``OSError`` when a file cannot be removed."""
        directory = self.run_dir(run)
        if directory is None or not directory.exists():
            return
        shutil.rmtree(directory)
        self._warned = {path for path in self._warned if path.parent != directory}

    def write(self, run: str, agent: str, record: dict[str, Any]) -> None:
        directory = self.run_dir(run)
        if directory is None:
            return
        path = directory / (_UNSAFE.sub("_", agent) + _SUFFIX)
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
            line = json.dumps({"ts": utc_now(), "run": run, "agent": agent, **record}, ensure_ascii=False, default=str)
            if self._redact is not None:
                line = self._redact(line)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except (OSError, TypeError, ValueError) as exc:
            if path not in self._warned:
                self._warned.add(path)
                log.warning("trace %s: %s", path, exc)


class TurnTrace:
    def __init__(self, writer: TraceWriter, run: str, agent: str, fields: dict[str, Any]) -> None:
        self.writer = writer
        self.run = run
        self.agent = agent
        self._base = {"turn": fields.pop("turn", None), "work_item": fields.pop("work_item", None) or None}
        self._started = time.monotonic()
        self._emit(_TURN_START, **fields)

    def _emit(self, kind: str, **data: Any) -> None:
        self.writer.write(self.run, self.agent, {_KIND: kind, **self._base, **data})

    def completion(self, step: int, completion: Completion, usd: float, latency_ms: int) -> None:
        u = completion.usage
        self._emit(_COMPLETION, step=step, text=completion.text,
                   tool_calls=[{"id": c.id, "name": c.name, "arguments": c.arguments} for c in completion.tool_calls],
                   stop_reason=completion.stop_reason, model=completion.model,
                   usage={"input": u.input_tokens, "output": u.output_tokens, "cache_write": u.cache_write_tokens,
                          "cache_read": u.cache_read_tokens},
                   usd=usd, latency_ms=latency_ms)

    def tool(self, step: int, call_id: str | None, name: str, arguments: Any, result: str, is_error: bool,
             latency_ms: int) -> None:
        self._emit(_TOOL_RESULT, step=step, call_id=call_id, name=name, arguments=arguments, result=result,
                   is_error=is_error, latency_ms=latency_ms)

    def retry(self, provider: str, attempt: int, delay_s: float, error: str) -> None:
        self._emit(_RETRY, provider=provider, attempt=attempt, delay_s=delay_s, error=error)

    def end(self, outcome: str, usage: Usage, error: str | None = None) -> None:
        self._emit(_TURN_END, outcome=outcome, usage={"input": usage.input_tokens, "output": usage.output_tokens},
                   usd=usage.usd, error=error, elapsed_ms=int((time.monotonic() - self._started) * 1000))


class _NullTurn(TurnTrace):
    """The trace of a turn that is not traced: every method is a no-op."""

    def __init__(self) -> None:  # noqa: D107 - no writer, no run
        self._base: dict[str, Any] = {}
        self._started = 0.0

    def _emit(self, kind: str, **data: Any) -> None:
        return None


NULL_TURN = _NullTurn()

"""Per-turn trace files: what every agent was asked, answered and called (``logging.trace_dir``).

One JSONL file per run and agent, ``<trace_dir>/<run>/<address>.jsonl``, with one record per event::

    turn_start   model, provider, effort, system_sha256, system_chars, prompt, tools, loop
    completion   step, text, tool_calls, stop_reason, model, usage, usd, latency_ms   (turn-loop providers)
    tool_result  step, call_id, name, arguments, result, is_error, latency_ms
    retry        provider, attempt, delay_s, error
    turn_end     outcome (submitted | error | usage_limit | provider_unavailable), usage, usd, error, elapsed_ms
    audit        tool, target                                                       (write-capable tool calls)

What is never written: environment variables, provider objects or headers, whole request objects, the system
prompt (only its hash and length: it is the same text for every turn of a role). Tool results arrive already
capped (``tools/base.py``) and command output already env-scrubbed; the writer's ``redact`` callback replaces
the values of secret-named variables in every line as a second line of defence. A write failure is logged
once per file and never reaches the agent.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adw.domain.envelope import Usage
from adw.llm.base import Completion

log = logging.getLogger(__name__)

RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def system_digest(system: str) -> str:
    return hashlib.sha256(system.encode("utf-8")).hexdigest()[:16]


class TraceWriter:
    def __init__(self, root: Path, *, redact: Callable[[str], str] | None = None) -> None:
        self.root = Path(root)
        self._redact = redact
        self._warned: set[Path] = set()

    def turn(self, run: str | None, agent: str, **fields: Any) -> TurnTrace:
        """A turn's trace; a turn outside a run (no run id in the metadata) traces nothing."""
        if not run or not RUN_ID.fullmatch(run):
            return NULL_TURN
        return TurnTrace(self, run, agent, fields)

    def write(self, run: str, agent: str, record: dict[str, Any]) -> None:
        if not RUN_ID.fullmatch(run):
            return
        path = self.root / run / (UNSAFE.sub("_", agent) + ".jsonl")
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            line = json.dumps({"ts": _now(), "run": run, "agent": agent, **record}, ensure_ascii=False, default=str)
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
        self._emit("turn_start", **fields)

    def _emit(self, kind: str, **data: Any) -> None:
        self.writer.write(self.run, self.agent, {"k": kind, **self._base, **data})

    def completion(self, step: int, completion: Completion, usd: float, latency_ms: int) -> None:
        u = completion.usage
        self._emit("completion", step=step, text=completion.text,
                   tool_calls=[{"id": c.id, "name": c.name, "arguments": c.arguments} for c in completion.tool_calls],
                   stop_reason=completion.stop_reason, model=completion.model,
                   usage={"input": u.input_tokens, "output": u.output_tokens, "cache_write": u.cache_write_tokens,
                          "cache_read": u.cache_read_tokens},
                   usd=usd, latency_ms=latency_ms)

    def tool(self, step: int, call_id: str | None, name: str, arguments: Any, result: str, is_error: bool,
             latency_ms: int) -> None:
        self._emit("tool_result", step=step, call_id=call_id, name=name, arguments=arguments, result=result,
                   is_error=is_error, latency_ms=latency_ms)

    def retry(self, provider: str, attempt: int, delay_s: float, error: str) -> None:
        self._emit("retry", provider=provider, attempt=attempt, delay_s=delay_s, error=error)

    def end(self, outcome: str, usage: Usage, error: str | None = None) -> None:
        self._emit("turn_end", outcome=outcome, usage={"input": usage.input_tokens, "output": usage.output_tokens},
                   usd=usage.usd, error=error, elapsed_ms=int((time.monotonic() - self._started) * 1000))


class _NullTurn(TurnTrace):
    """The trace of a turn that is not traced: every method is a no-op."""

    def __init__(self) -> None:  # noqa: D107 - no writer, no run
        self._base: dict[str, Any] = {}
        self._started = 0.0

    def _emit(self, kind: str, **data: Any) -> None:
        return None


NULL_TURN = _NullTurn()

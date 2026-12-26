"""Trace files: every turn's prompt, completions, tool calls and outcome, with secrets redacted; the log file."""

from __future__ import annotations

import json
import logging

import pytest

from src.agents.executor import AgentExecutor, ProviderUnavailable
from src.agents.schemas import ReviewDecision
from src.agents.trace import NULL_TURN, TraceWriter, system_digest
from src.llm.base import TransientLLMError
from src.llm.fake_provider import FakeProvider
from src.logging_setup import disable_file, enable_file
from src.secrets import redact
from src.tools.base import Tool, ToolAudit, ToolBox, schema
from tests.conftest import fake_catalog

AGENT = "wkr:develop/core/alice"


def _records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_a_turn_is_traced_with_its_tool_calls_and_outcome(tmp_path):
    writer = TraceWriter(tmp_path / "traces")

    async def read(path: str) -> str:
        return f"content of {path}"

    box = ToolBox(AGENT, [Tool("read_file", "read", schema({"path": {"type": "string"}}), read)], ToolAudit(), run="r1")

    def responder(request, step):
        if step == 0:
            return [("read_file", {"path": "a.py"})]
        return [("submit", {"verdict": "APPROVE", "comments": "ok"})]

    executor = AgentExecutor({"fake": FakeProvider(responder)}, fake_catalog(), trace=writer)
    _, usage = await executor.run(agent=AGENT, model="team-model", system="SYSTEM TEXT", prompt="do it",
                                  output=ReviewDecision, toolbox=box,
                                  metadata={"run": "r1", "turn": "worker_execute", "work_item": "W1/develop/core/K1"})
    path = tmp_path / "traces" / "r1" / "wkr_develop_core_alice.jsonl"
    records = _records(path)
    assert [r["k"] for r in records] == ["turn_start", "completion", "tool_result", "completion", "tool_result", "turn_end"]
    start = records[0]
    assert start["prompt"] == "do it" and start["provider"] == "fake" and start["model"] == "team-model"
    assert start["system_sha256"] == system_digest("SYSTEM TEXT") and "SYSTEM TEXT" not in path.read_text()
    assert start["turn"] == "worker_execute" and start["work_item"] == "W1/develop/core/K1" and start["loop"] == "turn"
    assert start["tools"] == ["read_file", "submit"]
    assert records[1]["tool_calls"][0]["name"] == "read_file" and records[1]["usage"]["input"] == 1000
    assert records[2]["name"] == "read_file" and records[2]["result"] == "content of a.py" and not records[2]["is_error"]
    assert records[4]["name"] == "submit" and records[4]["result"] == "accepted"
    assert records[-1]["outcome"] == "submitted" and records[-1]["usd"] == pytest.approx(usage.usd)
    assert all(r["run"] == "r1" and r["agent"] == AGENT and r["ts"] for r in records)


async def test_retries_and_failures_are_traced(tmp_path):
    writer = TraceWriter(tmp_path / "traces")

    def failing(request, step):
        raise TransientLLMError("429")

    executor = AgentExecutor({"fake": FakeProvider(failing)}, fake_catalog(), retry_delays=(0,), trace=writer)
    with pytest.raises(ProviderUnavailable):
        await executor.run(agent="director", model="claude-opus-5-5", system="s", prompt="p", output=ReviewDecision,
                           metadata={"run": "r1", "turn": "director_analyze"})
    records = _records(tmp_path / "traces" / "r1" / "director.jsonl")
    assert [r["k"] for r in records] == ["turn_start", "retry", "turn_end"]
    assert records[1]["provider"] == "fake" and records[1]["attempt"] == 1 and "429" in records[1]["error"]
    assert records[2]["outcome"] == "provider_unavailable" and "kept failing" in records[2]["error"]


async def test_secret_values_are_redacted_and_nothing_else_of_the_environment_is_written(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-value-123456")
    monkeypatch.setenv("HARMLESS_SETTING", "plain-value-7890")
    writer = TraceWriter(tmp_path / "traces", redact=redact)

    async def leak(path: str) -> str:
        return "the key is sk-secret-value-123456 and plain-value-7890"

    box = ToolBox("wkr:x", [Tool("read_file", "read", schema({"path": {"type": "string"}}), leak)], run="r1")

    def responder(request, step):
        return [("read_file", {"path": "k"})] if step == 0 else [("submit", {"verdict": "APPROVE", "comments": "ok"})]

    executor = AgentExecutor({"fake": FakeProvider(responder)}, fake_catalog(), trace=writer)
    await executor.run(agent="wkr:x", model="team-model", system="s", prompt="p", output=ReviewDecision, toolbox=box,
                       metadata={"run": "r1", "turn": "worker_execute"})
    text = (tmp_path / "traces" / "r1" / "wkr_x.jsonl").read_text(encoding="utf-8")
    assert "sk-secret-value-123456" not in text and "[redacted]" in text
    assert "plain-value-7890" in text and "HARMLESS_SETTING" not in text and "OPENAI_API_KEY" not in text


async def test_audit_records_reach_the_trace_through_the_sink(tmp_path):
    writer = TraceWriter(tmp_path / "traces")
    audit = ToolAudit()
    audit.sink = lambda agent, tool, target, run: writer.audit(run, agent, tool, target) if run else None

    async def write(path: str, content: str) -> str:
        return "ok"

    box = ToolBox("wkr:x", [Tool("write_file", "w", schema({"path": {"type": "string"}, "content": {"type": "string"}}),
                                 write, writes=True)], audit, run="r1")
    assert await box.call("write_file", {"path": "a.py", "content": "x"}) == "ok"
    assert audit.entries == [("wkr:x", "write_file", "a.py")]
    assert _records(tmp_path / "traces" / "r1" / "wkr_x.jsonl") [0] | {} == {
        **_records(tmp_path / "traces" / "r1" / "wkr_x.jsonl")[0], "k": "audit", "tool": "write_file", "target": "a.py"}


def test_turns_outside_a_run_and_bad_run_ids_are_not_traced(tmp_path):
    writer = TraceWriter(tmp_path / "traces")
    assert writer.turn(None, "a") is NULL_TURN and writer.turn("../x", "a") is NULL_TURN
    writer.write("../x", "a", {"k": "audit"})
    assert not (tmp_path / "traces").exists()
    NULL_TURN.end("submitted", __import__("src.domain.envelope", fromlist=["Usage"]).Usage())  # a no-op, never raises


def test_the_log_file_takes_adw_records_only_and_redacts(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_TOKEN", "tok-1234567890")
    root = logging.getLogger()
    old_level = root.level
    handler = enable_file(tmp_path / "logs" / "adw.log", "INFO")
    try:
        assert handler is not None and enable_file(tmp_path / "logs" / "adw.log") is handler  # once per path
        logging.getLogger("src.test").info("token tok-1234567890 used")
        logging.getLogger("other").warning("not ours")
        handler.flush()
        text = (tmp_path / "logs" / "adw.log").read_text(encoding="utf-8")
        assert "[redacted]" in text and "tok-1234567890" not in text and "not ours" not in text
    finally:
        disable_file(handler)
        root.setLevel(old_level)
    logging.getLogger("src.test").info("after")
    assert "after" not in (tmp_path / "logs" / "adw.log").read_text(encoding="utf-8")
    assert enable_file(None) is None


def test_the_trace_files_of_a_deleted_run_are_removed_and_those_of_other_runs_stay(tmp_path):
    writer = TraceWriter(tmp_path)
    writer.audit("r1", "wkr:develop/core/alice", "write_file", "a.py")
    writer.audit("r2", "wkr:develop/core/alice", "write_file", "b.py")
    assert writer.run_dir("r1") == tmp_path / "r1" and writer.run_dir("../x") is None
    writer.delete_run("r1")
    writer.delete_run("r1")  # nothing left to remove
    writer.delete_run("../x")  # an id that is no file name names no directory
    assert sorted(path.name for path in tmp_path.iterdir()) == ["r2"]
    writer.audit("r1", "director", "write_file", "c.py")  # a run with the same id is traced again
    assert (tmp_path / "r1" / "director.jsonl").is_file()


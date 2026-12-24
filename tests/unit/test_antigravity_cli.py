from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.llm import antigravity_cli
from src.llm.antigravity_cli import (
    AntigravityCli,
    AntigravitySession,
    CliFailure,
    ModelResponse,
    NotLoggedIn,
    PlanLimit,
    PromptEnd,
    ToolStep,
    model_ids,
    plan_limits,
    session_arguments,
    session_files,
)
from src.llm.base import TokenUsage
from src.llm.cli_process import CliProcess, CliProcessClosed

# Output of agy 1.6.3, collected on 2026-12-24 (the conversation ids are shortened).
MODELS = ("gemini-helium-high\tGemini Helium (High)\ngemini-helium-low\tGemini Helium (Low)\n"
          "gemini-4-hydrogen-high\tGemini Hydrogen (High)\n")
USAGE = json.dumps({
    "conversation_id": "", "status": "SUCCESS",
    "response": "Gemini Models\tWeekly Limit Remaining\t85%\t2026-12-30T19:16:04Z\n", "num_turns": 0,
    "command": {"name": "usage", "data": {"description": "Within each group, models share a weekly limit.", "groups": [
        {"name": "Gemini Models", "description": "Models within this group: Gemini Helium, Gemini Hydrogen", "buckets": [
            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 0.8547127842903137, "reset_time": "2026-12-30T19:16:04Z"}]}]}}})
INIT = {"event": "init", "conversation_id": "b5d1", "init": {
    "model": "gemini-helium-low", "cwd": "the workspace", "agent": "adw", "tools": ["ask_permission", "run_command"],
    "permission_mode": "request-review"}}
TURN = [
    {"event": "step_update", "step_update": {"conversation_id": "b5d1", "step_index": 0, "state": "DONE",
                                             "step_type": "user_input"}},
    {"event": "step_update", "step_update": {
        "conversation_id": "b5d1", "step_index": 1, "state": "DONE", "step_type": "agent_response",
        "duration_seconds": 3.58, "usage": {"input_tokens": 1315, "output_tokens": 187, "thinking_tokens": 150,
                                            "cache_read_tokens": 0, "total_tokens": 1502}}},
    {"event": "step_update", "step_update": {
        "conversation_id": "b5d1", "step_index": 2, "state": "ACTIVE", "step_type": "tool",
        "tool_name": "mcp_adw_read_file",
        "tool_info": {"name": "mcp_adw_read_file", "parameters": {"path": "notes.txt"}}}},
    {"event": "step_update", "step_update": {
        "conversation_id": "b5d1", "step_index": 2, "state": "DONE", "step_type": "tool",
        "tool_name": "mcp_adw_read_file", "duration_seconds": 0.03,
        "tool_info": {"name": "mcp_adw_read_file", "parameters": {"path": "notes.txt"}, "output": "note"}}},
    {"event": "step_update", "step_update": {"conversation_id": "b5d1", "step_index": 3, "state": "ACTIVE",
                                             "step_type": "agent_response", "text_delta": "Done. The re"}},
    {"event": "step_update", "step_update": {
        "conversation_id": "b5d1", "step_index": 3, "state": "DONE", "step_type": "agent_response", "text_delta": "\n",
        "duration_seconds": 1.66, "usage": {"input_tokens": 1848, "output_tokens": 34, "thinking_tokens": 13,
                                            "cache_read_tokens": 0, "total_tokens": 1882}}},
    {"event": "result", "result": {
        "conversation_id": "b5d1", "status": "SUCCESS", "response": "Done.\n", "duration_seconds": 14.4, "num_turns": 1,
        "usage": {"input_tokens": 3163, "output_tokens": 221, "thinking_tokens": 163, "cache_read_tokens": 0,
                  "total_tokens": 3384}}},
]
FAILED = {"event": "result", "result": {
    "conversation_id": "e0e8", "status": "ERROR", "response": "", "error": "failed to construct executor",
    "duration_seconds": 0, "num_turns": 1, "finished_reason": "error",
    "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 0}}}
ERROR_LINES = ["error: failed to construct executor",
               'AGY_ERROR: {"short_error":"failed to construct executor","status":"UNKNOWN","error_code":2,'
               '"code_kind":"grpc","retryable":false,"error_id":"bf5f-1"}']

# A stand-in for ``agy`` in a session: reports that it started, then answers every prompt with ``TURN``; the
# prompt "fail" ends like a prompt the CLI could not run.
SESSION_PROGRAM = textwrap.dedent("""
    import json, sys

    init, turn, failed, error_lines = json.loads(sys.argv[1])
    if "--no-init" not in sys.argv:
        print(json.dumps(init), flush=True)
    for line in sys.stdin:
        if json.loads(line)["message"]["content"] == "fail":
            print(json.dumps(failed), flush=True)
            sys.stderr.write("\\n".join(error_lines) + "\\n")
            sys.exit(3)
        for event in turn:
            print(json.dumps(event), flush=True)
""")


async def session(tmp_path: Path, *flags: str) -> AntigravitySession:
    directory = tmp_path / "session"
    directory.mkdir()
    scripted = json.dumps([INIT, TURN, FAILED, ERROR_LINES])
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", SESSION_PROGRAM, scripted, *flags, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    return AntigravitySession(CliProcess(process, "agy"), directory, ["read_file", "submit"])


def test_the_session_files_isolate_the_agent_and_name_the_tool_server(tmp_path):
    files = session_files(tmp_path, "You are the Worker.\n---\nRules", "http://127.0.0.1:5/mcp", "the-token",
                          ["read_file", "submit"])

    agent = files[Path("workspace", ".agents", "agents", "adw.md")]
    header, _, text = agent.partition("\n---\n\n")
    assert header.splitlines() == ["---", "name: adw",
                                   "description: One turn of an ADW agent, with the tools of ADW only.",
                                   "excludeDefaultComponents: true", "tools: []"]
    assert text == "You are the Worker.\n---\nRules"
    assert json.loads(files[Path("workspace", ".agents", "mcp_config.json")]) == {"mcpServers": {"adw": {
        "serverUrl": "http://127.0.0.1:5/mcp", "headers": {"Authorization": "Bearer the-token"},
        "timeoutSeconds": 86400, "tools": {"read_file": {"eager": True}, "submit": {"eager": True}}}}}
    assert json.loads(files[Path("settings.json")]) == {
        "useG1Credits": False, "allowNonWorkspaceAccess": False,
        "permissions": {"allow": ["mcp(adw/*)"],
                        "deny": ["command(*)", "write_file(*)", "read_file(*)", "read_url(*)", "execute_url(*)"]},
        "trustedWorkspaces": [str(tmp_path / "workspace")]}
    assert len(files) == 3


def test_the_session_command_speaks_stream_json_as_the_agent_of_adw(tmp_path):
    assert session_arguments(tmp_path, "gemini-helium-low") == (
        "--no-server", "--agent", "adw", "--settings", str(tmp_path / "settings.json"),
        "--input-format", "stream-json", "--output-format", "stream-json", "--model", "gemini-helium-low")


def test_the_model_ids_are_the_first_column_of_the_model_list():
    assert model_ids(MODELS) == ["gemini-helium-high", "gemini-helium-low", "gemini-4-hydrogen-high"]
    assert model_ids("\n") == []


def test_the_plan_limits_are_read_from_the_usage_output():
    reset = datetime(2026, 12, 30, 19, 16, 4, tzinfo=UTC).timestamp()

    assert plan_limits(USAGE) == [PlanLimit(0.8547127842903137, reset)]
    assert plan_limits("Gemini Models\tWeekly Limit Remaining\t85%\n") == []
    assert plan_limits(json.dumps({"command": {"data": {"groups": [{"buckets": [{"remaining_fraction": 0.0}]}]}}})) \
        == [PlanLimit(0.0, None)]
    assert plan_limits(json.dumps({"command": {"name": "usage"}})) == []


async def test_a_session_reports_the_agent_and_the_events_of_a_prompt(tmp_path):
    started = await session(tmp_path)
    try:
        agent = await started.started()
        await started.prompt("go")
        events = [await started.read() for _ in range(5)]
    finally:
        await started.aclose()

    assert agent == "adw"
    assert events == [
        ModelResponse(TokenUsage(input_tokens=1315, output_tokens=187)),
        ToolStep("mcp_adw_read_file", own=True, finished=False),
        ToolStep("mcp_adw_read_file", own=True, finished=True),
        ModelResponse(TokenUsage(input_tokens=1848, output_tokens=34)),
        PromptEnd(None, TokenUsage(input_tokens=3163, output_tokens=221)),
    ]
    assert not (tmp_path / "session").exists()


async def test_a_tool_of_the_cli_is_not_one_of_adws(tmp_path):
    started = await session(tmp_path)
    foreign = {"event": "step_update", "step_update": {"state": "ACTIVE", "step_type": "tool",
                                                       "tool_name": "manage_task"}}
    alike = {"event": "step_update", "step_update": {"state": "ACTIVE", "step_type": "tool",
                                                     "tool_name": "mcp_adw_other_read_file"}}
    try:
        assert started._event(foreign) == ToolStep("manage_task", own=False, finished=False)
        assert started._event(alike) == ToolStep("mcp_adw_other_read_file", own=False, finished=False)
        assert started._event({"event": "step_update", "step_update": {"step_type": "unknown"}}) is None
        assert started._event({"event": "result"}) is None
    finally:
        await started.kill()

    assert not (tmp_path / "session").exists()


def test_cached_input_tokens_are_booked_apart():
    counted = {"input_tokens": 1000, "output_tokens": 50, "thinking_tokens": 20, "cache_read_tokens": 600}

    assert antigravity_cli._usage(counted) == TokenUsage(input_tokens=400, output_tokens=50, cache_read_tokens=600)
    assert antigravity_cli._usage(None) == TokenUsage()


async def test_a_failed_prompt_ends_with_its_error_and_what_the_cli_wrote_about_it(tmp_path):
    started = await session(tmp_path)
    try:
        await started.started()
        await started.prompt("fail")
        end = await started.read()
    finally:
        await started.aclose()

    assert end == PromptEnd("failed to construct executor", TokenUsage())
    assert started.failure() == CliFailure("UNKNOWN", retryable=False)


async def test_a_session_whose_process_ended_cannot_be_read(tmp_path):
    started = await session(tmp_path)
    try:
        await started.started()
        await started.prompt("fail")
        await started.read()
        with pytest.raises(CliProcessClosed, match="agy stopped"):
            await started.read()
    finally:
        await started.aclose()


async def test_a_cli_that_does_not_report_its_start_is_given_up(tmp_path, monkeypatch):
    monkeypatch.setattr(antigravity_cli, "_START_TIMEOUT", 0.2)
    started = await session(tmp_path, "--no-init")
    try:
        with pytest.raises(CliProcessClosed, match="did not start"):
            await started.started()
    finally:
        await started.kill()


# A stand-in for the ``agy`` program itself. A session writes down how it was started and reports the agent.
CLI_PROGRAM = textwrap.dedent("""\
    #!{python}
    import json, os, sys
    from pathlib import Path

    args = sys.argv[1:]
    if args == ["login", "--status"]:
        print({login!r})
        sys.exit({login_code})
    if args == ["models"]:
        sys.stdout.write({models!r})
        sys.exit(0)
    if args == ["usage", "--json"]:
        print({usage!r})
        sys.exit(0)
    if args == ["sleep"]:
        import time
        time.sleep(60)
    files = {{str(p.relative_to(Path.cwd().parent)): p.read_text() for p in Path.cwd().parent.rglob("*") if p.is_file()}}
    Path({record!r}).write_text(json.dumps({{"args": args, "cwd": os.getcwd(), "files": files}}))
    print(json.dumps({{"event": "init", "init": {{"agent": args[args.index("--agent") + 1]}}}}), flush=True)
    sys.stdin.read()
""")
posix_only = pytest.mark.skipif(os.name == "nt", reason="the stand-in for the CLI is a script with a shebang line")


def stand_in(tmp_path: Path, *, login: str = "Signed in as someone@example.test (Google OAuth).",
             login_code: int = 0) -> AntigravityCli:
    program = tmp_path / "agy"
    program.write_text(CLI_PROGRAM.format(python=sys.executable, login=login, login_code=login_code, models=MODELS,
                                          usage=USAGE, record=str(tmp_path / "record.json")))
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    return AntigravityCli(str(program))


@pytest.fixture
def adw_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("ADW_HOME", str(home))
    return home


@posix_only
async def test_a_session_is_started_in_a_workspace_of_its_own(tmp_path, adw_home):
    cli = stand_in(tmp_path)

    started = await cli.start_session(model="gemini-helium-low", system="You are the Worker.",
                                      url="http://127.0.0.1:5/mcp", token="the-token", tools=["submit"])
    try:
        agent = await started.started()
        record = json.loads((tmp_path / "record.json").read_text())
        directory = Path(record["cwd"]).parent
    finally:
        await started.aclose()

    assert agent == "adw"
    assert directory.parent == (adw_home / "antigravity").resolve() and directory.name.startswith("session-")
    assert Path(record["cwd"]).name == "workspace"
    assert record["args"] == list(session_arguments(directory, "gemini-helium-low"))
    assert record["files"] == {str(path): text for path, text in session_files(
        directory, "You are the Worker.", "http://127.0.0.1:5/mcp", "the-token", ["submit"]).items()}
    assert stat.S_IMODE((adw_home / "antigravity").stat().st_mode) == 0o700
    assert not directory.exists()


@posix_only
async def test_a_session_that_cannot_be_started_leaves_no_directory(tmp_path, adw_home):
    with pytest.raises(CliProcessClosed, match="agy could not be started"):
        await AntigravityCli(str(tmp_path / "missing")).start_session(
            model="m", system="s", url="http://127.0.0.1:5/mcp", token="t", tools=[])

    assert list((adw_home / "antigravity").iterdir()) == []


@posix_only
async def test_the_commands_of_the_cli_are_read(tmp_path, adw_home):
    cli = stand_in(tmp_path)

    assert await cli.account_login() is True
    assert await cli.models() == ["gemini-helium-high", "gemini-helium-low", "gemini-4-hydrogen-high"]
    assert [limit.remaining for limit in await cli.plan_limits()] == [0.8547127842903137]


@posix_only
async def test_a_login_without_an_account_and_a_missing_login_are_told_apart(tmp_path, adw_home):
    assert await stand_in(tmp_path, login="Using an API key.").account_login() is False
    with pytest.raises(NotLoggedIn):
        await stand_in(tmp_path, login="Not signed in.", login_code=1).account_login()


@posix_only
async def test_a_command_that_does_not_end_is_stopped(tmp_path, adw_home, monkeypatch):
    monkeypatch.setattr(antigravity_cli, "_COMMAND_TIMEOUT", 0.3)

    with pytest.raises(CliProcessClosed, match="agy sleep did not end"):
        await stand_in(tmp_path)._run("sleep")
    with pytest.raises(CliProcessClosed, match="agy models could not be started"):
        await AntigravityCli(str(tmp_path / "missing")).models()

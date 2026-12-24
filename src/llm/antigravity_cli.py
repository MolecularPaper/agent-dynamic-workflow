"""The Antigravity CLI (``agy``) as the ``antigravity`` provider drives it: a session, and its commands.

What follows was observed by running agy 1.6.3 on Windows with the login of a Google account (2026-12-24),
unless it names the documentation (https://antigravity.google/docs/cli/reference and the pages beside it, read
2026-12-23 and 2026-12-24). The CLI is changed often: a newer version may behave differently.

Session
- One process serves one session: ``agy --no-server --agent adw --settings <file> --input-format stream-json
  --output-format stream-json --model <id>``. Every session has a directory of its own below
  ``antigravity_working_dir()``, created for the operator alone and removed with the session. The process is
  started in the ``workspace`` directory of it.
- The workspace holds what the CLI reads from the directory it runs in, and the settings file lies beside it:
  - ``.agents/agents/adw.md``, the definition of the agent: ADW's system prompt as its text, under a header
    that leaves out the tools and the instructions of the CLI (``excludeDefaultComponents: true``,
    ``tools: []``). The model keeps the tools of the MCP server and three tools of the CLI
    (``list_resources``, ``read_resource``, ``manage_task``).
  - ``.agents/mcp_config.json``, the MCP server that has ADW's tools (``src/llm/mcp_http.py``): its address,
    its token, and every tool marked ``eager``, which hands the model the tool itself (``mcp_adw_<tool>``).
    ``timeoutSeconds`` replaces the CLI's limit of 180 seconds for a tool call (documentation): ADW's tools end
    by their own limits.
  - ``settings.json``, named on the command line: only the tools of the MCP server run without asking, the
    command, file and URL tools of the CLI are denied, the workspace is a trusted one (the agent definition
    of another one is not read) and no credits are spent once the plan is used up (``useG1Credits``).
- A prompt is one line on the standard input. The CLI answers with events, one JSON object per line:
  ``init`` once, before the first prompt; ``step_update`` for every step, where a finished ``agent_response``
  is one request to the model with its tokens and a ``tool`` step names the tool when it starts and when it
  ends; ``result`` when the work on a prompt ends, with the tokens of the session so far.
- A prompt that failed ends with a ``result`` of the status ``ERROR``. The CLI then writes ``AGY_ERROR: {...}``
  to its error output (the gRPC status of the failure, and whether repeating may help) and exits.
- Tokens: ``input_tokens`` is read as including ``cache_read_tokens``, as the Gemini API counts them
  (https://ai.google.dev/api/generate-content, ``promptTokenCount``); no sample had cached tokens, so the CLI
  itself did not show it. The thinking tokens are part of ``output_tokens``.

Commands
- ``agy login --status`` ends with 0 and names the login (``... (Google OAuth).``). Its output holds the
  address of the account: it is neither logged nor put into a message. A CLI that is not logged in was not
  observed; the documentation says that the command ends with 1 then.
- ``agy models`` writes one model per line: its id, a tab, its display name.
- ``agy usage --json`` holds the limits of the plan (``command.data.groups[].buckets[]`` with
  ``remaining_fraction`` and ``reset_time``). Two readings of an unchanged account differed by up to 0.008.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from src.llm.base import TokenUsage
from src.llm.cli_process import CliProcess, CliProcessClosed, start_cli_process
from src.paths import antigravity_working_dir

log = logging.getLogger(__name__)

_NAME = "agy"  # what the messages of a broken exchange call the process
AGENT = "adw"  # the agent the session runs; ``init`` names it
_MCP_SERVER = "adw"  # the name of the MCP server in the settings of the session
_TOOL_PREFIX = f"mcp_{_MCP_SERVER}_"  # what the CLI puts before the name of a tool of that server
_OWNER_ONLY = 0o700  # mode of the directories: no other account reads the token or writes settings there
_SESSION_PREFIX = "session-"
_WORKSPACE = "workspace"  # directory of a session directory the process is started in
_AGENT_FILE = Path(_WORKSPACE, ".agents", "agents", f"{AGENT}.md")
_MCP_CONFIG_FILE = Path(_WORKSPACE, ".agents", "mcp_config.json")
_SETTINGS_FILE = "settings.json"
_AGENT_HEADER = "\n".join((
    "---",
    f"name: {AGENT}",
    "description: One turn of an ADW agent, with the tools of ADW only.",
    "excludeDefaultComponents: true",
    "tools: []",
    "---",
    "",
    ""))
# The tools of the CLI that the settings deny whatever their argument is.
_DENIED = ("command(*)", "write_file(*)", "read_file(*)", "read_url(*)", "execute_url(*)")
_TOOL_TIMEOUT_SECONDS = 24 * 60 * 60  # see the module docstring
_START_TIMEOUT = 60.0  # seconds the CLI gets to report that it started (``init``)
_COMMAND_TIMEOUT = 60.0  # seconds a command of the CLI may take

# Events of a session and their members
_INIT = "init"
_STEP = "step_update"
_RESULT = "result"
_MODEL_STEP = "agent_response"
_TOOL_STEP = "tool"
_STEP_DONE = "DONE"
_RESULT_OK = "SUCCESS"
_ERROR_LINE = "AGY_ERROR:"  # starts the line of the error output that describes a failed prompt

_ACCOUNT_LOGIN = "(Google OAuth)"  # part of the login status of an account, whose plan pays for the sessions


class NotLoggedIn(Exception):
    """The CLI has no login."""


@dataclass(frozen=True)
class ModelResponse:
    """A finished response of the model: one request to it, with the tokens it used."""

    usage: TokenUsage


@dataclass(frozen=True)
class ToolStep:
    """A tool call of the model, reported when it starts and when it ends (``finished``). ``name`` is the tool
    as the model calls it; ``own`` says that it is one of ADW's tools."""

    name: str
    own: bool
    finished: bool


@dataclass(frozen=True)
class PromptEnd:
    """The end of the work on a prompt: the ``error`` it failed with (None when it ended by itself) and the
    tokens of the session so far."""

    error: str | None
    usage: TokenUsage


Event = ModelResponse | ToolStep | PromptEnd


@dataclass(frozen=True)
class CliFailure:
    """What the CLI wrote about a failed prompt: the name of the gRPC status and whether repeating may help."""

    status: str
    retryable: bool


@dataclass(frozen=True)
class PlanLimit:
    """One limit of the plan: the fraction that is left and when it is full again (epoch seconds, or None)."""

    remaining: float
    resets_at: float | None


def _usage(counted: Any) -> TokenUsage:
    """The tokens the CLI counted, as ADW books them (see the module docstring)."""
    if not isinstance(counted, dict):
        return TokenUsage()
    cached = int(counted.get("cache_read_tokens") or 0)
    return TokenUsage(input_tokens=max(int(counted.get("input_tokens") or 0) - cached, 0),
                      output_tokens=int(counted.get("output_tokens") or 0), cache_read_tokens=cached)


def session_files(directory: Path, system: str, url: str, token: str, tools: list[str]) -> dict[Path, str]:
    """The files of the session ``directory`` by their path in it (see the module docstring)."""
    server = {"serverUrl": url, "headers": {"Authorization": f"Bearer {token}"},
              "timeoutSeconds": _TOOL_TIMEOUT_SECONDS, "tools": {name: {"eager": True} for name in tools}}
    settings = {"useG1Credits": False, "allowNonWorkspaceAccess": False,
                "permissions": {"allow": [f"mcp({_MCP_SERVER}/*)"], "deny": list(_DENIED)},
                "trustedWorkspaces": [str(directory / _WORKSPACE)]}
    return {_AGENT_FILE: _AGENT_HEADER + system,
            _MCP_CONFIG_FILE: json.dumps({"mcpServers": {_MCP_SERVER: server}}),
            Path(_SETTINGS_FILE): json.dumps(settings)}


def session_arguments(directory: Path, model: str) -> tuple[str, ...]:
    """The arguments of the command that starts the session of ``directory``."""
    return ("--no-server", "--agent", AGENT, "--settings", str(directory / _SETTINGS_FILE),
            "--input-format", "stream-json", "--output-format", "stream-json", "--model", model)


def _reset_time(text: Any) -> float | None:
    try:
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


def plan_limits(output: str) -> list[PlanLimit]:
    """The limits in the output of ``agy usage --json``; none when it has another form."""
    try:
        data = json.loads(output)["command"]["data"]
        buckets = [bucket for group in data["groups"] for bucket in group["buckets"]]
        return [PlanLimit(float(bucket["remaining_fraction"]), _reset_time(bucket.get("reset_time")))
                for bucket in buckets]
    except (ValueError, TypeError, KeyError, AttributeError):
        return []


def model_ids(output: str) -> list[str]:
    """The ids in the output of ``agy models``."""
    return [line.split("\t", 1)[0].strip() for line in output.splitlines() if line.strip()]


class AntigravitySession:
    """A started session in its ``directory``. ``tools`` are the names of ADW's tools."""

    def __init__(self, process: CliProcess, directory: Path, tools: list[str]):
        self._process = process
        self._directory = directory
        self._own = frozenset(_TOOL_PREFIX + name for name in tools)

    async def started(self) -> str:
        """Wait for the CLI to report that it started; returns the agent it runs."""
        try:
            return await asyncio.wait_for(self._started(), _START_TIMEOUT)
        except TimeoutError as exc:
            raise CliProcessClosed(self._process.stopped(f"it did not start in {_START_TIMEOUT:.0f}s")) from exc

    async def _started(self) -> str:
        while True:
            message = await self._process.read()
            if message.get("event") == _INIT:
                told = message.get(_INIT)
                return str(told.get("agent") or "") if isinstance(told, dict) else ""

    async def prompt(self, text: str) -> None:
        await self._process.send({"event": "user", "message": {"content": text}})

    async def read(self) -> Event:
        """The next event the provider acts on. Raises ``CliProcessClosed`` when the process ended."""
        while True:
            event = self._event(await self._process.read())
            if event is not None:
                return event

    def _event(self, message: dict[str, Any]) -> Event | None:
        name = message.get("event")
        told = message.get(name) if isinstance(name, str) else None
        if not isinstance(told, dict):
            return None
        if name == _RESULT:
            failed = told.get("status") != _RESULT_OK
            error = str(told.get("error") or told.get("status") or "unknown error") if failed else None
            return PromptEnd(error, _usage(told.get("usage")))
        if name != _STEP:
            return None
        kind, finished = told.get("step_type"), told.get("state") == _STEP_DONE
        if kind == _MODEL_STEP and finished:
            return ModelResponse(_usage(told.get("usage")))
        if kind == _TOOL_STEP:
            tool = str(told.get("tool_name") or "")
            return ToolStep(tool, tool in self._own, finished)
        return None

    def failure(self) -> CliFailure | None:
        """What the CLI wrote about the prompt that failed; complete once the process ended (``aclose``)."""
        for line in reversed(self._process.stderr_tail):
            if line.startswith(_ERROR_LINE):
                try:
                    told = json.loads(line[len(_ERROR_LINE):])
                except ValueError:
                    return None
                if isinstance(told, dict):
                    return CliFailure(str(told.get("status") or ""), told.get("retryable") is True)
        return None

    async def aclose(self) -> None:
        """Let the process end (it does when its input closes) and remove the directory of the session."""
        try:
            await self._process.aclose()
        finally:
            self._remove()

    async def kill(self) -> None:
        """End the process at once and remove the directory of the session."""
        try:
            await self._process.kill()
        finally:
            self._remove()

    def _remove(self) -> None:
        shutil.rmtree(self._directory, ignore_errors=True)


class AntigravityCli:
    """The ``agy`` program at ``path``."""

    def __init__(self, path: str):
        self._path = path

    async def start_session(self, *, model: str, system: str, url: str, token: str,
                            tools: list[str]) -> AntigravitySession:
        """Start a session whose model has the ``tools`` of the MCP server at ``url``."""
        directory = Path(tempfile.mkdtemp(prefix=_SESSION_PREFIX, dir=_working_dir())).resolve()
        try:
            for path, text in session_files(directory, system, url, token, tools).items():
                target = directory / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            process = await start_cli_process(_NAME, (self._path, *session_arguments(directory, model)),
                                              directory / _WORKSPACE)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return AntigravitySession(process, directory, tools)

    async def account_login(self) -> bool:
        """Whether the CLI is logged in with an account, whose plan pays for the sessions. Raises ``NotLoggedIn``
        when it has no login."""
        code, output = await self._run("login", "--status")
        if code != 0:
            raise NotLoggedIn
        return _ACCOUNT_LOGIN in output

    async def models(self) -> list[str]:
        code, output = await self._run("models")
        if code != 0:
            raise CliProcessClosed(f"{_NAME} models ended with code {code}")
        return model_ids(output)

    async def plan_limits(self) -> list[PlanLimit]:
        code, output = await self._run("usage", "--json")
        if code != 0:
            raise CliProcessClosed(f"{_NAME} usage ended with code {code}")
        return plan_limits(output)

    async def _run(self, *arguments: str) -> tuple[int, str]:
        """Run a command of the CLI to its end; returns its exit code and its output."""
        what = f"{_NAME} {arguments[0]}"
        try:
            process = await asyncio.create_subprocess_exec(
                self._path, *arguments, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, cwd=_working_dir())
        except OSError as exc:
            raise CliProcessClosed(f"{what} could not be started ({self._path}): {exc}") from exc
        try:
            output, _ = await asyncio.wait_for(process.communicate(), _COMMAND_TIMEOUT)
        except TimeoutError as exc:
            raise CliProcessClosed(f"{what} did not end in {_COMMAND_TIMEOUT:.0f}s") from exc
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        return process.returncode or 0, output.decode(errors="replace")


def _working_dir() -> Path:
    """``antigravity_working_dir()``, created for the operator alone."""
    directory = antigravity_working_dir()
    directory.mkdir(mode=_OWNER_ONLY, parents=True, exist_ok=True)
    return directory

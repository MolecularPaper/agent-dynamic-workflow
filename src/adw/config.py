"""Configuration loaded from ``.adw/config.yaml`` in the target project plus environment variables.

Secrets (API keys, bot tokens) are only read from environment variables and are
never written to config files or messenger posts.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
from pathlib import Path
from typing import Final, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from adw.domain.envelope import RUN_ID_LIKE
from adw.errors import SetupError
from adw.gitops.naming import BRANCH_NAMESPACE
from adw.llm.base import (
    ANTHROPIC_PROVIDER,
    KIND_ANTHROPIC,
    KIND_CLAUDE_CODE,
    KIND_FAKE,
    KIND_GEMINI,
    KIND_OPENAI_COMPAT,
)

log = logging.getLogger(__name__)

CONFIG_PATH = ".adw/config.yaml"
MODELS_PATH = ".adw/models.yaml"  # the operator's model catalog unless models.catalog_path names another file


def adw_home() -> Path:
    """The operator's ADW directory (``$ADW_HOME``, default ``~/.adw``): worktrees, secrets, ledger, traces."""
    return Path(os.environ.get("ADW_HOME", "~/.adw")).expanduser()



class ProviderConfig(BaseModel):
    # claude_code: Claude through the Claude Code CLI login (e.g. a Pro/Max subscription) instead of an API key
    kind: Literal["anthropic", "claude_code", "openai_compat", "gemini", "fake"]
    api_key_env: str | None = None
    base_url: str | None = None
    cli_path: str | None = None  # claude_code: the `claude` executable (default: found on PATH)
    # OpenAI reasoning models require max_completion_tokens; many compatible servers only accept max_tokens.
    max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_completion_tokens"
    # false takes the provider out of the organization without removing its entry (the three default providers
    # are merged back into every configuration, so deleting one of them does not disable it)
    enabled: bool = True

    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env) if self.api_key_env else None

    def available(self) -> bool:
        if not self.enabled:
            return False
        if self.kind == KIND_FAKE:
            return True
        if self.kind == KIND_CLAUDE_CODE:
            # claude-agent-sdk runs the CLI it ships before one on PATH (a service's PATH often lacks ~/.local/bin)
            return bool(self.cli_path or bundled_claude_cli() or shutil.which("claude"))
        if self.api_key_env is None:  # e.g. local Ollama/vLLM without auth
            return self.base_url is not None
        return bool(self.api_key())


def bundled_claude_cli() -> str | None:
    """The Claude Code CLI that ships inside claude-agent-sdk (the 'claude-code' extra), or None."""
    try:
        import importlib.util

        spec = importlib.util.find_spec("claude_agent_sdk")
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    for root in spec.submodule_search_locations:
        for name in ("claude", "claude.exe"):
            path = Path(root) / "_bundled" / name
            if path.is_file():
                return str(path)
    return None


def default_providers() -> dict[str, ProviderConfig]:
    return {
        ANTHROPIC_PROVIDER: ProviderConfig(kind=KIND_ANTHROPIC, api_key_env="ANTHROPIC_API_KEY"),
        "openai": ProviderConfig(kind=KIND_OPENAI_COMPAT, api_key_env="OPENAI_API_KEY"),
        "gemini": ProviderConfig(kind=KIND_GEMINI, api_key_env="GEMINI_API_KEY"),
    }


class ModelsConfig(BaseModel):
    management_model: str = "claude-opus-5-5"
    management_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    strategy: Literal["cost_efficient", "balanced", "quality_first"] = "balanced"
    catalog_path: str | None = None  # extra catalog merged over the packaged one
    providers: dict[str, ProviderConfig] = Field(default_factory=default_providers)


class WorkflowConfig(BaseModel):
    max_feedback_rounds: int = Field(default=3, ge=0)
    max_rejects: int = Field(default=2, ge=0)
    max_agent_turns: int = Field(default=40, ge=1)
    budget_usd: float = Field(default=20.0, gt=0, allow_inf_nan=False)
    max_parallel_llm: int = Field(default=8, ge=1)  # 0 would block every LLM call for good (a semaphore of 0)
    # On start, re-dispatch the pending messages of every unfinished run the messenger knows (after a restart).
    auto_resume: bool = True
    # When a provider keeps failing after the executor's own retries (seconds), its messages wait for a cooldown
    # of the n-th entry in minutes (the last entry repeats) and are re-dispatched automatically; an empty list
    # leaves them pending until `/adw resume`.
    retry_backoff_minutes: list[float] = Field(default_factory=lambda: [1.0, 2.0, 4.0, 8.0, 16.0, 30.0])
    # A handler that fails for a reason other than its provider (the turn limit, a crashed tool, a bug) leaves
    # its message pending and gets a fresh attempt after handler_retry_seconds, up to max_handler_attempts in
    # all. After that a Worker's partial work is handed to its Leader; any other message is reported as
    # undeliverable (a "dead letter": pending, never re-dispatched on its own, redelivered by the operator).
    max_handler_attempts: int = Field(default=3, ge=1)
    handler_retry_seconds: float = Field(default=30.0, ge=0, allow_inf_nan=False)
    # What a reviewer does when its feedback rounds are spent. arbitrate: its superior decides in one turn
    # (accept as it is, revise with binding instructions, or redo) and no verdict is turned into an approval
    # silently. accept: the former behaviour (accept with open issues, an ESCALATION for the record).
    review_limit_action: Literal["arbitrate", "accept"] = "arbitrate"
    # The same tool call repeated more than tool_repeat_limit times without a file change in between is
    # answered with an error; a Worker gets a note after tool_idle_limit calls without a change. 0 disables.
    tool_repeat_limit: int = Field(default=3, ge=0)
    tool_idle_limit: int = Field(default=30, ge=0)
    # A model whose provider names a wait of at least this many minutes (a spent daily quota) is taken out of
    # the routing until then and its Department and Team agents move to the next eligible model. 0: never.
    failover_after_minutes: float = Field(default=15.0, ge=0, allow_inf_nan=False)
    # enforce: the parts of one plan (work orders, department orders, team assignments, worker tasks) declare
    # the paths they change; two parts that share a path must be ordered by a dependency, a part is issued when
    # what it depends on is merged, and a Worker cannot submit changes outside its task's paths. off: plans
    # are free-form and parallel parts may edit the same file (the merge then fails and is resolved by a task).
    ownership: Literal["off", "enforce"] = "enforce"
    # Also move agents when a plan usage limit (e.g. the Claude subscription) pauses a provider. Off by
    # default: the move is kept after the limit resets, and the next eligible model is usually a weaker one.
    failover_on_usage_limit: bool = False

    @field_validator("retry_backoff_minutes")
    @classmethod
    def _positive_minutes(cls, value: list[float]) -> list[float]:
        if any(not math.isfinite(v) or v <= 0 for v in value):
            raise ValueError("retry_backoff_minutes entries must be positive numbers")
        return value

    @property
    def enforces_ownership(self) -> bool:
        """True when plans declare the paths they change and a Worker is held to the paths of its task."""
        return self.ownership == "enforce"

    @property
    def accepts_at_review_limit(self) -> bool:
        """True when a reviewer out of feedback rounds accepts the work instead of asking its superior."""
        return self.review_limit_action == "accept"


GITHUB_TOKEN_ENV = "GITHUB_TOKEN"  # environment variable that holds the token for the GitHub API
GITLAB_TOKEN_ENV = "GITLAB_TOKEN"  # environment variable that holds the token for the GitLab API


class GitConfig(BaseModel):
    remote: str = "origin"
    push: bool = True
    create_pr: bool = True
    # Where the PR (GitHub) or merge request (GitLab) is opened. auto: github.com remotes use GitHub,
    # remotes whose host contains "gitlab" or matches gitlab_url use GitLab.
    hosting: Literal["auto", "github", "gitlab"] = "auto"
    gitlab_url: str | None = None  # self-hosted GitLab base URL, e.g. https://git.example.com
    keep_branches: bool = True
    worktree_root: str | None = None  # default: ~/.adw/worktrees/<project>


# ``tools.sandbox.kind``: where the commands of Workers and the final checks run.
SANDBOX_NONE: Final = "none"  # on this host, as this user
SANDBOX_DOCKER: Final = "docker"  # each in a new container


class SandboxConfig(BaseModel):
    """Where Worker commands and the final checks run.

    ``none``: directly on the host, in the worktree (isolation is left to the machine ADW runs on).
    ``docker``: in a throw-away container per command that sees only the worktree (mounted at
    ``/work``), runs as the calling user without capabilities, and gets no host environment and, by
    default, no network.
    """

    kind: Literal["none", "docker"] = SANDBOX_NONE
    image: str = "python:3.12-slim"  # must contain the project's tools (pytest, ruff, ...)
    network: str = "none"  # docker --network; "bridge" when tests need to download packages
    memory: str | None = "4g"
    cpus: float | None = Field(default=2.0, gt=0, allow_inf_nan=False)
    pids_limit: int | None = Field(default=512, ge=1)
    docker_path: str = "docker"
    extra_args: list[str] = Field(default_factory=list)  # e.g. ["--tmpfs", "/tmp"]


class ToolsConfig(BaseModel):
    allowed_commands: list[str] = Field(
        default_factory=lambda: ["pytest", "python -m pytest", "ruff", "npm test", "npm run lint", "go test"]
    )
    command_timeout: int = Field(default=600, ge=1)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)


class ChecksConfig(BaseModel):
    commands: list[str] = Field(default_factory=list)
    # gate: a failing check command is not just quoted in the final report. The Director gets a work order to
    # make the checks pass (the commands, exit codes and output tails are its objective), up to max_fix_rounds
    # times; a run that still fails then ends with `checks_passed: false` in its FINAL_REPORT.
    gate: bool = False
    max_fix_rounds: int = Field(default=2, ge=0)


class RulesConfig(BaseModel):
    paths: list[str] = Field(default_factory=lambda: ["AGENTS.md", ".adw/rules"])


class DiscordConfig(BaseModel):
    guild_id: int | None = None
    token_env: str = "DISCORD_BOT_TOKEN"
    control_channel: str = "adw-control"
    org_channel: str = "adw-org"
    runs_forum: str = "adw-runs"
    dept_channel_prefix: str = "adw-dept-"
    avatar_base_url: str | None = None

    def token(self) -> str | None:
        return os.environ.get(self.token_env)


MIRROR_BRANCH = re.compile(re.escape(BRANCH_NAMESPACE) + r"[A-Za-z0-9][A-Za-z0-9._-]*")


class LedgerMirrorConfig(BaseModel):
    """Copy the file ledger to a branch of the project's remote and push the run branches with it, so a
    machine that can be replaced (a cloud container) loses nothing: ``restore`` brings both back at start."""

    enabled: bool = False
    branch: str = f"{BRANCH_NAMESPACE}ledger"  # orphan branch holding the ledger directory; under adw/ like the run branches
    interval_seconds: int = Field(default=300, ge=10)
    push_branches: bool = True  # also push every local adw/* branch (run, department, team, worker)

    @field_validator("branch")
    @classmethod
    def _mirror_branch(cls, value: str) -> str:
        if not MIRROR_BRANCH.fullmatch(value) or RUN_ID_LIKE.fullmatch(value[len(BRANCH_NAMESPACE):]):
            raise ValueError(f"must be {BRANCH_NAMESPACE}<name> and <name> must not look like a run id")
        return value


class FileMessengerConfig(BaseModel):
    """``messenger.type: file``: the in-memory transport with an append-only JSONL ledger per run, rebuilt
    on restart (one serving process per ledger directory)."""

    dir: str | None = None  # default $ADW_HOME/ledger/<project>; a relative path is relative to the project
    fsync: bool = True  # fsync every record (a crash loses nothing acknowledged)
    mirror: LedgerMirrorConfig = Field(default_factory=LedgerMirrorConfig)


# ``messenger.type``: the transport the organization's messages travel on.
MESSENGER_DISCORD: Final = "discord"
MESSENGER_MEMORY: Final = "memory"  # kept in the process only: tests
MESSENGER_FILE: Final = "file"  # the in-memory transport with a ledger file per run


class MessengerConfig(BaseModel):
    type: Literal["discord", "memory", "file"] = MESSENGER_DISCORD
    discord: DiscordConfig = Field(default_factory=DiscordConfig)
    file: FileMessengerConfig = Field(default_factory=FileMessengerConfig)


class LoggingConfig(BaseModel):
    """Optional files: a per-turn trace of every agent (prompts, completions, tool calls) and an ``adw.*``
    log. Neither contains environment variables; values of secret-named variables are redacted."""

    trace_dir: str | None = None  # None: no trace; a relative path is relative to the project
    file: str | None = None  # None: log to stderr only
    level: Literal["DEBUG", "INFO", "WARNING"] = "INFO"  # level of the log file


# Words a secret variable name must contain (the dashboard store accepts such names only) and that the shell tool
# removes from the environment of every command it runs (tools/shell.py extends the list).
SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD")

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
# Defaults of the dashboard settings, shared with the command line options and the server that take the same values.
DASHBOARD_HOST = "127.0.0.1"
DASHBOARD_PORT = 8765
DASHBOARD_TOKEN_ENV = "ADW_DASHBOARD_TOKEN"


class DashboardConfig(BaseModel):
    """Local admin web page (``adw dashboard``, or inside ``adw serve`` when enabled). It has no
    authentication on the loopback address. Bound to the network it is read-only: actions (start,
    answer, cancel, resume) need the token named by ``token_env`` in the ``X-ADW-Token`` header, and the
    settings and secrets pages cannot write at all."""

    enabled: bool = False  # also serve it from `adw serve`
    host: str = DASHBOARD_HOST
    port: int = Field(default=DASHBOARD_PORT, ge=0, le=65535)  # 0 = any free port
    # Host names/addresses browsers use to reach a dashboard that is not on the loopback address (a
    # wildcard bind such as 0.0.0.0 needs them: requests with any other Host header are refused).
    allowed_hosts: list[str] = Field(default_factory=list)
    # Environment variable holding the token network clients must send in X-ADW-Token for actions. Unset
    # variable = no actions from the network (the messenger remains the control plane).
    token_env: str = DASHBOARD_TOKEN_ENV

    def on_loopback(self) -> bool:
        return self.host.strip().lower() in LOOPBACK_HOSTS


def unknown_keys(model: type[BaseModel], data: dict, prefix: str = "") -> list[str]:
    """Dotted paths in ``data`` that no field of ``model`` (recursively) accepts. Typos are not refused (the
    dashboard's repair flow and older files keep working), they are reported."""
    found: list[str] = []
    for key, value in data.items():
        field = model.model_fields.get(str(key))
        if field is None:
            found.append(f"{prefix}{key}")
            continue
        sub = field.annotation
        if isinstance(sub, type) and issubclass(sub, BaseModel) and isinstance(value, dict):
            if sub is ProviderConfig:
                continue
            found += unknown_keys(sub, value, f"{prefix}{key}.")
    return found


class AdwConfig(BaseModel):
    project: str = "project"
    messenger: MessengerConfig = Field(default_factory=MessengerConfig)
    dashboard: DashboardConfig = Field(default_factory=DashboardConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    workflow: WorkflowConfig = Field(default_factory=WorkflowConfig)
    git: GitConfig = Field(default_factory=GitConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    checks: ChecksConfig = Field(default_factory=ChecksConfig)
    rules: RulesConfig = Field(default_factory=RulesConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    @classmethod
    def load(cls, project_root: Path) -> AdwConfig:
        path = project_root / CONFIG_PATH
        if not path.exists():
            return cls(project=project_root.name)
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                raise SetupError(f"{CONFIG_PATH}: the top level must be a mapping")
            data.setdefault("project", project_root.name)
            # merge user providers over defaults
            providers = default_providers()
            for name, cfg in ((data.get("models") or {}).get("providers") or {}).items():
                providers[name] = ProviderConfig.model_validate(cfg)
            cfg = cls.model_validate(data)
            for key in unknown_keys(cls, data):
                log.warning("%s: unknown setting %s is ignored (a typo? the dashboard drops it on save)", CONFIG_PATH, key)
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError, AttributeError) as exc:
            # unreadable, not UTF-8 (a hand-edited file saved as cp949), malformed or invalid: one SetupError
            raise SetupError(f"{CONFIG_PATH}: {exc}") from exc
        cfg.models.providers = providers
        return cfg

    @staticmethod
    def _operator_path(value: str, project_root: Path, setting: str, what: str) -> Path:
        """An operator directory or file named in the configuration: ``~`` expanded, a relative path relative to
        the project (git resolved such paths against the repository while Python used the process's working
        directory: the worktree landed in one place and the runtime looked in another)."""
        path = Path(value).expanduser()
        path = path.resolve() if path.is_absolute() else (project_root / path).resolve()
        if path.is_relative_to(project_root.resolve()):
            log.warning("%s %s is inside the repository: %s become untracked files there", setting, path, what)
        return path

    def worktree_root(self, project_root: Path) -> Path:
        """Where Worker worktrees are created (default ``$ADW_HOME/worktrees/<project>``)."""
        if self.git.worktree_root:
            return self._operator_path(self.git.worktree_root, project_root, "git.worktree_root", "worktrees")
        return adw_home() / "worktrees" / project_root.name

    def ledger_dir(self, project_root: Path) -> Path:
        """Where the file messenger keeps its ledger (default ``$ADW_HOME/ledger/<project>``)."""
        if self.messenger.file.dir:
            return self._operator_path(self.messenger.file.dir, project_root, "messenger.file.dir", "ledger files")
        return adw_home() / "ledger" / project_root.name

    def trace_dir(self, project_root: Path) -> Path | None:
        if not self.logging.trace_dir:
            return None
        return self._operator_path(self.logging.trace_dir, project_root, "logging.trace_dir", "trace files")

    def log_file(self, project_root: Path) -> Path | None:
        if not self.logging.file:
            return None
        return self._operator_path(self.logging.file, project_root, "logging.file", "log files")

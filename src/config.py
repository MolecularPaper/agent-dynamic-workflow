"""Configuration loaded from ``.adw/config.yaml`` in the target project plus environment variables.

Secrets (API keys, bot tokens) are only read from environment variables and are
never written to config files or messenger posts.
"""

from __future__ import annotations

import logging
import math
import os
import re
from pathlib import Path
from typing import Final, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from src.domain.envelope import RUN_ID_LIKE
from src.errors import SetupError
from src.explain import explain_read_failure
from src.gitops.naming import BRANCH_NAMESPACE
from src.i18n import t
from src.llm.base import (
    ANTHROPIC_PROVIDER,
    KIND_ANTHROPIC,
    KIND_ANTIGRAVITY,
    KIND_CLAUDE_CODE,
    KIND_CODEX,
    KIND_FAKE,
    KIND_GEMINI,
    KIND_OPENAI_COMPAT,
)
from src.paths import adw_home, antigravity_cli, claude_cli, codex_cli

log = logging.getLogger(__name__)

CONFIG_PATH = ".adw/config.yaml"
MODELS_PATH = ".adw/models.yaml"  # the operator's model catalog unless models.catalog_path names another file
_WORKTREE_ROOT = ".adw/worktree"  # where Worker worktrees are created unless git.worktree_root names another directory


class ProviderConfig(BaseModel):
    # claude_code: Claude through the Claude Code CLI login (e.g. a Pro/Max subscription) instead of an API key
    # codex: the models of the Codex CLI through its login (e.g. a ChatGPT plan)
    # antigravity: the models of the Antigravity CLI through its login (the plan of a Google account)
    kind: Literal["anthropic", "claude_code", "codex", "antigravity", "openai_compat", "gemini", "fake"]
    api_key_env: str | None = None
    base_url: str | None = None
    cli_path: str | None = None  # claude_code, codex, antigravity: the CLI executable (default: found on PATH)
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
            return claude_cli(self.cli_path) is not None
        if self.kind == KIND_CODEX:
            return codex_cli(self.cli_path) is not None
        if self.kind == KIND_ANTIGRAVITY:
            return antigravity_cli(self.cli_path) is not None
        if self.api_key_env is None:  # e.g. local Ollama/vLLM without auth
            return self.base_url is not None
        return bool(self.api_key())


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
    # Review loop limits: FEEDBACK rounds per attempt (conflict rounds are counted the same way, separately)
    # and REJECTs per work item. 0: no limit (the run budget is then the only bound of a review loop, and it
    # does not count the turns on a subscription login).
    max_feedback_rounds: int = Field(default=3, ge=0)
    max_rejects: int = Field(default=2, ge=0)
    max_agent_turns: int = Field(default=40, ge=1)
    # What a run may be billed before it asks for more: the cost of turns on a subscription login is not counted.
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
            raise ValueError(t("errors.config.positive_numbers"))
        return value

    @property
    def enforces_ownership(self) -> bool:
        """True when plans declare the paths they change and a Worker is held to the paths of its task."""
        return self.ownership == "enforce"

    @property
    def accepts_at_review_limit(self) -> bool:
        """True when a reviewer out of feedback rounds accepts the work instead of asking its superior."""
        return self.review_limit_action == "accept"

    def feedback_rounds_spent(self, rounds: int) -> bool:
        """True when ``rounds`` FEEDBACK (or conflict) rounds reach ``max_feedback_rounds``; never when it is 0."""
        return 0 < self.max_feedback_rounds <= rounds

    def rejects_spent(self, rejects: int) -> bool:
        """True when ``rejects`` REJECTs reach ``max_rejects``; never when it is 0."""
        return 0 < self.max_rejects <= rejects


GITHUB_TOKEN_ENV = "GITHUB_TOKEN"  # environment variable that holds the token for the GitHub API
# environment variable for a token that only reads the builds of the program (src/desktop/update_source.py)
UPDATE_TOKEN_ENV = "ADW_UPDATE_TOKEN"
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
    worktree_root: str | None = None  # default: .adw/worktree in the project; a relative path is relative to it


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
    # Command prefixes the runtime runs for an agent: a Worker's ``run_command``, and the final checks the
    # Director names in its dispatch plan (there is no setting for those commands).
    allowed_commands: list[str] = Field(
        default_factory=lambda: ["pytest", "python -m pytest", "ruff", "npm test", "npm run lint", "go test"]
    )
    command_timeout: int = Field(default=600, ge=1)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)


class RulesConfig(BaseModel):
    paths: list[str] = Field(default_factory=lambda: ["AGENTS.md", ".adw/rules"])


_DISCORD_NAME_LIMIT = 100  # characters Discord accepts in the name of a channel or a category


class DiscordConfig(BaseModel):
    guild_id: int | None = None
    token_env: str = "DISCORD_BOT_TOKEN"
    # the category that holds this project's channels; None: the project name (``AdwConfig.discord_category``)
    category: str | None = Field(default=None, max_length=_DISCORD_NAME_LIMIT)
    control_channel: str = "adw-control"
    org_channel: str = "adw-org"
    runs_forum: str = "adw-runs"
    dept_channel_prefix: str = "adw-dept-"
    avatar_base_url: str | None = None

    def token(self) -> str | None:
        return os.environ.get(self.token_env)


_MIRROR_BRANCH = re.compile(re.escape(BRANCH_NAMESPACE) + r"[A-Za-z0-9][A-Za-z0-9._-]*")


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
        if not _MIRROR_BRANCH.fullmatch(value) or RUN_ID_LIKE.fullmatch(value[len(BRANCH_NAMESPACE):]):
            raise ValueError(t("errors.config.mirror_branch", namespace=BRANCH_NAMESPACE))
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
    """Optional files: a per-turn trace of every agent (prompts, completions, tool calls) and an ``src.*``
    log. Neither contains environment variables; values of secret-named variables are redacted."""

    trace_dir: str | None = None  # None: no trace; a relative path is relative to the project
    file: str | None = None  # None: log to stderr only
    level: Literal["DEBUG", "INFO", "WARNING"] = "INFO"  # level of the log file


# The dashboard is not configurable: it has no authentication, so the desktop application serves it on the
# loopback address only, on the port of its ``--port`` option.
DASHBOARD_HOST = "127.0.0.1"
DASHBOARD_PORT = 8765  # default of ``--port``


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
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    workflow: WorkflowConfig = Field(default_factory=WorkflowConfig)
    git: GitConfig = Field(default_factory=GitConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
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
                raise SetupError(t("errors.config.not_a_mapping", path=CONFIG_PATH))
            data.setdefault("project", project_root.name)
            # Validated before anything is read out of a section: a section of the wrong shape (``models: 5``)
            # is then refused with the path of the item, not with the AttributeError of reading into it.
            cfg = cls.model_validate(data)
            for key in unknown_keys(cls, data):
                log.warning("%s: unknown setting %s is ignored (a typo? the dashboard drops it on save)", CONFIG_PATH, key)
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
            # unreadable, not UTF-8 (a hand-edited file saved as cp949), malformed or invalid: one SetupError
            raise SetupError(f"{CONFIG_PATH}: {explain_read_failure(exc)}") from exc
        cfg.models.providers = default_providers() | cfg.models.providers  # the file's providers over the defaults
        return cfg

    @staticmethod
    def _operator_path(value: str, project_root: Path, setting: str, what: str | None) -> Path:
        """An operator directory or file named in the configuration: ``~`` expanded, a relative path relative to
        the project (git resolved such paths against the repository while Python used the process's working
        directory: the worktree landed in one place and the runtime looked in another). ``what`` names the files
        that show up as untracked files when the path is inside the repository; None for the worktree root,
        which ``GitService`` looks after."""
        path = Path(value).expanduser()
        path = path.resolve() if path.is_absolute() else (project_root / path).resolve()
        if what is not None and path.is_relative_to(project_root.resolve()):
            log.warning("%s %s is inside the repository: %s become untracked files there", setting, path, what)
        return path

    def worktree_root(self, project_root: Path) -> Path:
        """Where Worker worktrees are created (default ``.adw/worktree`` in the project). ``GitService`` keeps a
        root inside the repository out of the repository's status and warns where it cannot, so no warning is
        logged here."""
        return self._operator_path(self.git.worktree_root or _WORKTREE_ROOT, project_root, "git.worktree_root", None)

    def ledger_dir(self, project_root: Path) -> Path:
        """Where the file messenger keeps its ledger (default ``$ADW_HOME/ledger/<project>``)."""
        if self.messenger.file.dir:
            return self._operator_path(self.messenger.file.dir, project_root, "messenger.file.dir", "ledger files")
        return adw_home() / "ledger" / project_root.name

    def discord_category(self) -> str:
        """Name of the Discord category that holds this project's channels and keeps them apart from those of
        another project on the same server (default: the project name)."""
        name = (self.messenger.discord.category or "").strip() or self.project.strip()
        return name[:_DISCORD_NAME_LIMIT]

    def trace_dir(self, project_root: Path) -> Path | None:
        if not self.logging.trace_dir:
            return None
        return self._operator_path(self.logging.trace_dir, project_root, "logging.trace_dir", "trace files")

    def log_file(self, project_root: Path) -> Path | None:
        if not self.logging.file:
            return None
        return self._operator_path(self.logging.file, project_root, "logging.file", "log files")

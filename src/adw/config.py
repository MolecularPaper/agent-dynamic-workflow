"""Configuration loaded from ``.adw/config.yaml`` in the target project plus environment variables.

Secrets (API keys, bot tokens) are only read from environment variables and are
never written to config files or messenger posts.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError

from adw.errors import SetupError  # re-exported: most callers import it from here

log = logging.getLogger(__name__)

CONFIG_PATH = ".adw/config.yaml"




class ProviderConfig(BaseModel):
    # claude_code: Claude through the Claude Code CLI login (e.g. a Pro/Max subscription) instead of an API key
    kind: Literal["anthropic", "claude_code", "openai_compat", "gemini", "fake"]
    api_key_env: str | None = None
    base_url: str | None = None
    cli_path: str | None = None  # claude_code: the `claude` executable (default: found on PATH)
    # OpenAI reasoning models require max_completion_tokens; many compatible servers only accept max_tokens.
    max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_completion_tokens"

    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env) if self.api_key_env else None

    def available(self) -> bool:
        if self.kind == "fake":
            return True
        if self.kind == "claude_code":
            return bool(self.cli_path or shutil.which("claude"))
        if self.api_key_env is None:  # e.g. local Ollama/vLLM without auth
            return self.base_url is not None
        return bool(self.api_key())


def default_providers() -> dict[str, ProviderConfig]:
    return {
        "anthropic": ProviderConfig(kind="anthropic", api_key_env="ANTHROPIC_API_KEY"),
        "openai": ProviderConfig(kind="openai_compat", api_key_env="OPENAI_API_KEY"),
        "gemini": ProviderConfig(kind="gemini", api_key_env="GEMINI_API_KEY"),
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


class SandboxConfig(BaseModel):
    """Where Worker commands and the final checks run.

    ``none``: directly on the host, in the worktree (isolation is left to the machine ADW runs on).
    ``docker``: in a throw-away container per command that sees only the worktree (mounted at
    ``/work``), runs as the calling user without capabilities, and gets no host environment and, by
    default, no network.
    """

    kind: Literal["none", "docker"] = "none"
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


class MessengerConfig(BaseModel):
    type: Literal["discord", "memory"] = "discord"
    discord: DiscordConfig = Field(default_factory=DiscordConfig)


# Words a secret variable name must contain (the dashboard store accepts such names only) and that the shell tool
# removes from the environment of every command it runs (tools/shell.py extends the list).
SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD")

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


class DashboardConfig(BaseModel):
    """Local admin web page (``adw dashboard``, or inside ``adw serve`` when enabled). It has no
    authentication on the loopback address. Bound to the network it is read-only: actions (start,
    answer, cancel, resume) need the token named by ``token_env`` in the ``X-ADW-Token`` header, and the
    settings and secrets pages cannot write at all."""

    enabled: bool = False  # also serve it from `adw serve`
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=0, le=65535)  # 0 = any free port
    # Host names/addresses browsers use to reach a dashboard that is not on the loopback address (a
    # wildcard bind such as 0.0.0.0 needs them: requests with any other Host header are refused).
    allowed_hosts: list[str] = Field(default_factory=list)
    # Environment variable holding the token network clients must send in X-ADW-Token for actions. Unset
    # variable = no actions from the network (the messenger remains the control plane).
    token_env: str = "ADW_DASHBOARD_TOKEN"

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

    def worktree_root(self, project_root: Path) -> Path:
        """Where Worker worktrees are created. A relative ``git.worktree_root`` is relative to the project (git
        resolved it against the repository while Python used the process's working directory: the worktree
        landed in one place and the runtime looked in another)."""
        if self.git.worktree_root:
            root = Path(self.git.worktree_root).expanduser()
            root = root.resolve() if root.is_absolute() else (project_root / root).resolve()
            if root.is_relative_to(project_root.resolve()):
                log.warning("git.worktree_root %s is inside the repository: worktrees become untracked files there",
                            root)
            return root
        return Path(os.environ.get("ADW_HOME", "~/.adw")).expanduser() / "worktrees" / project_root.name

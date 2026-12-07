"""Wire providers, catalog, router, git and messenger into a Runtime."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

from adw.agents.executor import AgentExecutor
from adw.config import MODELS_PATH, SANDBOX_DOCKER, SANDBOX_NONE, AdwConfig
from adw.errors import SetupError
from adw.gitops.pr import HostedPullRequests
from adw.gitops.service import GitService, require_git
from adw.llm.base import (
    ANTHROPIC_PROVIDER,
    KIND_ANTHROPIC,
    KIND_CLAUDE_CODE,
    KIND_GEMINI,
    KIND_OPENAI_COMPAT,
    AgentLoopProvider,
    LLMProvider,
)
from adw.llm.catalog import ModelCatalog
from adw.llm.router import ModelRouter
from adw.messaging.base import Messenger
from adw.secrets import redact
from adw.tools.base import ToolAudit

log = logging.getLogger(__name__)


def catalog_file(cfg: AdwConfig, project_root: Path) -> Path:
    """The operator's model catalog: ``models.catalog_path`` (a relative path is relative to the project) or
    ``MODELS_PATH`` in the project."""
    return project_root / (cfg.models.catalog_path or MODELS_PATH)


def load_catalog(cfg: AdwConfig, project_root: Path) -> ModelCatalog:
    return ModelCatalog.load(catalog_file(cfg, project_root))


def build_router(cfg: AdwConfig, catalog: ModelCatalog, providers: set[str]) -> ModelRouter:
    """The router over ``providers``, the names of the providers that can be used."""
    return ModelRouter(catalog, providers, cfg.models.management_model, cfg.models.strategy,
                       provider_kinds={n: p.kind for n, p in cfg.models.providers.items()})


def build_providers(cfg: AdwConfig, catalog: ModelCatalog) -> dict[str, LLMProvider | AgentLoopProvider]:
    providers: dict[str, LLMProvider | AgentLoopProvider] = {}
    fallback_models = frozenset(m.id for m in catalog.all() if m.server_fallbacks)
    for name, pc in cfg.models.providers.items():
        if not pc.available():
            continue
        if pc.kind == KIND_ANTHROPIC:
            from adw.llm.anthropic_provider import AnthropicProvider

            providers[name] = AnthropicProvider(api_key=pc.api_key(), fallback_models=fallback_models)
        elif pc.kind == KIND_CLAUDE_CODE:
            from adw.llm.claude_code_provider import ClaudeCodeProvider

            providers[name] = ClaudeCodeProvider(cli_path=pc.cli_path)
        elif pc.kind == KIND_OPENAI_COMPAT:
            from adw.llm.openai_compat_provider import OpenAICompatProvider

            providers[name] = OpenAICompatProvider(name, pc.api_key(), pc.base_url, pc.max_tokens_param)
        elif pc.kind == KIND_GEMINI:
            try:
                from adw.llm.gemini_provider import GeminiProvider

                providers[name] = GeminiProvider(pc.api_key())
            except Exception as exc:  # noqa: BLE001 - optional extra missing
                log.warning("provider %s is skipped: %s (install the 'gemini' extra)", name, exc)
                continue
    return providers


def build_runtime(project_root: Path, messenger: Messenger, cfg: AdwConfig | None = None, *,
                  require_providers: bool = True):
    """``require_providers=False`` builds a runtime that only reads and posts messages (the standalone
    dashboard): no LLM key or Docker is needed, and its handlers must not be started."""
    from adw.orchestration.runtime import Runtime

    cfg = cfg or AdwConfig.load(project_root)
    catalog = load_catalog(cfg, project_root)
    providers = build_providers(cfg, catalog)
    if require_providers:
        require_git()  # before the first run, not at the first merge an hour into it
    if require_providers and ANTHROPIC_PROVIDER not in providers:
        raise SetupError("Management agents require Claude: set ANTHROPIC_API_KEY, or set "
                         "models.providers.anthropic.kind to claude_code to use the Claude Code login "
                         "(needs the logged-in `claude` CLI and the 'claude-code' extra)")
    sandbox = cfg.tools.sandbox
    if sandbox.kind == SANDBOX_NONE:
        log.warning("tools.sandbox.kind is none: Worker commands and the final checks run on this host as this user, "
                    "outside the file sandbox, and code they run can read this process's environment (secrets "
                    "included). Set tools.sandbox.kind to docker for repositories you do not fully trust")
    if require_providers and sandbox.kind == SANDBOX_DOCKER and shutil.which(sandbox.docker_path) is None:
        raise SetupError(f"tools.sandbox.kind is docker but `{sandbox.docker_path}` was not found; install Docker "
                         "or set tools.sandbox.kind to none")
    router = build_router(cfg, catalog, set(providers))
    trace = None
    trace_dir = cfg.trace_dir(project_root)
    if trace_dir is not None:
        from adw.agents.trace import TraceWriter

        trace = TraceWriter(trace_dir, redact=redact)
    executor = AgentExecutor(providers, catalog, cfg.workflow.max_agent_turns, cfg.workflow.max_parallel_llm,
                             trace=trace, tool_repeat_limit=cfg.workflow.tool_repeat_limit,
                             tool_idle_limit=cfg.workflow.tool_idle_limit)
    audit = ToolAudit()
    if trace is not None:
        def audit_sink(agent: str, tool: str, target: str, run: str | None, trace: TraceWriter = trace) -> None:
            if run:
                trace.audit(run, agent, tool, target)
        audit.sink = audit_sink
    git = GitService(project_root, cfg.worktree_root(project_root))
    mirror = None
    mirror_cfg = cfg.messenger.file.mirror
    ledger_dir = getattr(messenger, "ledger_dir", None)
    if mirror_cfg.enabled and require_providers:  # only the serving process mirrors; observers never push
        if ledger_dir is None:
            log.warning("messenger.file.mirror is enabled but messenger.type is %s: nothing to mirror",
                        cfg.messenger.type)
        else:
            from adw.orchestration.mirror import LedgerMirror

            mirror = LedgerMirror(git, ledger_dir, remote=cfg.git.remote, branch=mirror_cfg.branch,
                                  interval=mirror_cfg.interval_seconds, push_branches=mirror_cfg.push_branches,
                                  errors=[])
    return Runtime(config=cfg, messenger=messenger, git=git, executor=executor, router=router,
                   pr_creator=HostedPullRequests(cfg.git), audit=audit, mirror=mirror)


def build_app(project_root: Path, messenger: Messenger, cfg: AdwConfig, *, serve: bool):
    """The runtime of a process, bound to its messenger. With ``serve`` it runs agents and receives the
    commands the messenger takes from the user. Without it the runtime only reads and posts messages (the
    standalone dashboard, the observe mode of the desktop application): no command reaches it and its
    handlers must not be started."""
    runtime = build_runtime(project_root, messenger, cfg, require_providers=serve)
    messenger.commands = runtime if serve else None
    return runtime

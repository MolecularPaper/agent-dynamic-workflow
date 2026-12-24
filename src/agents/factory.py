"""Wire providers, catalog, router, git and messenger into a Runtime."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Collection
from pathlib import Path

from src.agents.executor import AgentExecutor
from src.config import MODELS_PATH, SANDBOX_DOCKER, SANDBOX_NONE, AdwConfig
from src.errors import SetupError
from src.gitops.pr import HostedPullRequests
from src.gitops.service import GitService, require_git
from src.llm.base import (
    ANTHROPIC_PROVIDER,
    CLI_LOGIN_KINDS,
    KIND_ANTHROPIC,
    KIND_ANTIGRAVITY,
    KIND_CLAUDE_CODE,
    KIND_CODEX,
    KIND_GEMINI,
    KIND_OPENAI_COMPAT,
    AgentLoopProvider,
    LLMProvider,
)
from src.llm.catalog import ModelCatalog
from src.llm.router import ModelRouter
from src.messaging.base import Messenger
from src.paths import configured_cli, program_at
from src.problems import CLAUDE_CODE_MISSING, CLAUDE_UNAVAILABLE, CLI_PATH_INVALID, DOCKER_MISSING
from src.secrets import redact
from src.tools.base import ToolAudit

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
            from src.llm.anthropic_provider import AnthropicProvider

            providers[name] = AnthropicProvider(api_key=pc.api_key(), fallback_models=fallback_models)
        elif pc.kind == KIND_CLAUDE_CODE:
            from src.llm.claude_code_provider import ClaudeCodeProvider

            providers[name] = ClaudeCodeProvider(cli_path=pc.cli_path)
        elif pc.kind == KIND_CODEX:
            from src.llm.codex_provider import CodexProvider

            providers[name] = CodexProvider(cli_path=pc.cli_path)
        elif pc.kind == KIND_ANTIGRAVITY:
            from src.llm.antigravity_provider import AntigravityProvider

            providers[name] = AntigravityProvider(cli_path=pc.cli_path)
        elif pc.kind == KIND_OPENAI_COMPAT:
            from src.llm.openai_compat_provider import OpenAICompatProvider

            providers[name] = OpenAICompatProvider(name, pc.api_key(), pc.base_url, pc.max_tokens_param)
        elif pc.kind == KIND_GEMINI:
            try:
                from src.llm.gemini_provider import GeminiProvider

                providers[name] = GeminiProvider(pc.api_key())
            except Exception as exc:  # noqa: BLE001 - optional extra missing
                log.warning("provider %s is skipped: %s (install the 'gemini' extra)", name, exc)
                continue
    return providers


def require_cli_paths(cfg: AdwConfig) -> None:
    """Refuse to start when an enabled provider names its CLI (``cli_path``) and no program can be started from
    that path: every model call of the provider would fail the way it fails on a machine without the CLI."""
    for name, provider in cfg.models.providers.items():
        cli = configured_cli(provider.cli_path) if provider.enabled and provider.kind in CLI_LOGIN_KINDS else None
        if cli is not None and program_at(cli) is None:
            raise SetupError(f"프로바이더 {name}의 'CLI 경로'에서 실행할 수 있는 프로그램을 찾지 못했습니다. 설정의 모델 "
                             "화면에서 'CLI 경로'에 폴더가 아닌 프로그램 파일의 전체 경로를 적으세요. 칸을 비우면 "
                             "프로그램을 자동으로 찾습니다.", problem=CLI_PATH_INVALID)


def require_management_provider(cfg: AdwConfig, providers: Collection[str]) -> None:
    """Refuse to start without the provider the Management agents run on (``providers``: the usable ones)."""
    if ANTHROPIC_PROVIDER in providers:
        return
    entry = cfg.models.providers.get(ANTHROPIC_PROVIDER)
    if entry is not None and entry.enabled and entry.kind == KIND_CLAUDE_CODE:
        raise SetupError("관리 역할 에이전트(Director, Division, HR)가 사용할 claude 프로그램을 찾을 수 없습니다. Claude "
                         "Code를 설치하세요. 설치했는데도 찾지 못하면 설정의 모델 화면에서 'CLI 경로'에 프로그램의 "
                         "위치를 적으세요.", problem=CLAUDE_CODE_MISSING)
    raise SetupError("관리 역할 에이전트(Director, Division, HR)가 사용할 Claude가 준비되지 않았습니다. 설정의 "
                     "'API 키·토큰'에서 ANTHROPIC_API_KEY를 저장하세요. API 키 대신 Claude Code 로그인을 사용하려면 "
                     "프로바이더 anthropic의 '종류'를 claude_code로 변경하세요(로그인한 claude 프로그램과 "
                     "'claude-code' 추가 구성 요소가 필요합니다).", problem=CLAUDE_UNAVAILABLE)


def require_sandbox(cfg: AdwConfig) -> None:
    """Refuse to start when Worker commands are to run in Docker and this machine has no docker program."""
    sandbox = cfg.tools.sandbox
    if sandbox.kind == SANDBOX_DOCKER and shutil.which(sandbox.docker_path) is None:
        raise SetupError(f"설정의 '실행 위치'가 docker인데 docker 프로그램({sandbox.docker_path})을 찾을 수 없습니다. "
                         "Docker를 설치하거나 '실행 위치'를 none으로 변경하세요.", problem=DOCKER_MISSING)


def build_runtime(project_root: Path, messenger: Messenger, cfg: AdwConfig | None = None, *,
                  require_providers: bool = True):
    """``require_providers=False`` builds a runtime that only reads and posts messages (the observe mode of
    the desktop application): no LLM key or Docker is needed, and its handlers must not be started."""
    from src.orchestration.runtime import Runtime

    cfg = cfg or AdwConfig.load(project_root)
    catalog = load_catalog(cfg, project_root)
    providers = build_providers(cfg, catalog)
    if require_providers:
        require_git()  # before the first run, not at the first merge an hour into it
        require_cli_paths(cfg)
        require_management_provider(cfg, providers)
    if cfg.tools.sandbox.kind == SANDBOX_NONE:
        log.warning("tools.sandbox.kind is none: Worker commands and the final checks run on this host as this user, "
                    "outside the file sandbox, and code they run can read this process's environment (secrets "
                    "included). Set tools.sandbox.kind to docker for repositories you do not fully trust")
    if require_providers:
        require_sandbox(cfg)
    router = build_router(cfg, catalog, set(providers))
    trace = None
    trace_dir = cfg.trace_dir(project_root)
    if trace_dir is not None:
        from src.agents.trace import TraceWriter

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
            from src.orchestration.mirror import LedgerMirror

            mirror = LedgerMirror(git, ledger_dir, remote=cfg.git.remote, branch=mirror_cfg.branch,
                                  interval=mirror_cfg.interval_seconds, push_branches=mirror_cfg.push_branches,
                                  errors=[])
    return Runtime(config=cfg, messenger=messenger, git=git, executor=executor, router=router,
                   pr_creator=HostedPullRequests(cfg.git), audit=audit, mirror=mirror)


def build_app(project_root: Path, messenger: Messenger, cfg: AdwConfig, *, serve: bool):
    """The runtime of a process, bound to its messenger. With ``serve`` it runs agents and receives the
    commands the messenger takes from the user. Without it the runtime only reads and posts messages (the
    observe mode of the desktop application): no command reaches it and its handlers must not be started."""
    runtime = build_runtime(project_root, messenger, cfg, require_providers=serve)
    messenger.commands = runtime if serve else None
    return runtime

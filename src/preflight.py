"""Checks before the runtime starts: every problem the start would end with, found in one pass.

The start itself stops at its first problem, so an operator who is setting a project up would resolve one, start
again and meet the next. ``start_errors`` calls the checks of the start path themselves (``require_git``,
``require_cli_paths``, ``require_management_provider``, ``require_sandbox``, ``build_router``, the Discord
settings), so what it reports and what the start refuses cannot differ. ``login_warning`` asks the Claude Code CLI
whether someone is logged in: the runtime starts without a login, and the first model call of a run would fail.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from src.agents import factory
from src.config import MESSENGER_DISCORD, AdwConfig
from src.diagnosis import Diagnosis
from src.errors import SetupError
from src.gitops.service import require_git
from src.llm.base import KIND_CLAUDE_CODE
from src.paths import claude_cli
from src.problems import CLAUDE_CODE_LOGIN
from src.tools.shell import ProgramRunner, run_program

log = logging.getLogger(__name__)
_STATUS_ARGS = ("auth", "status")  # prints the login state as JSON; exit code 1 when no one is logged in
_STATUS_TIMEOUT = 20  # seconds the CLI gets to answer
_NOT_LOGGED_IN_EXIT = 1
_AUTH_METHOD = "authMethod"  # field of that JSON
_NO_AUTH = "none"  # its value when the CLI has no credential at all
_T = TypeVar("_T")


def start_errors(project_root: Path, cfg: AdwConfig) -> list[SetupError]:
    """Every ``SetupError`` the start of a serving runtime would end with, in the order the start checks.
    A check that depends on a failed one (the router on the catalog) is left out."""
    found: list[SetupError] = []

    def attempt(check: Callable[[], _T]) -> _T | None:
        try:
            return check()
        except SetupError as exc:
            found.append(exc)
            return None

    attempt(require_git)
    attempt(lambda: factory.require_cli_paths(cfg))
    catalog = attempt(lambda: factory.load_catalog(cfg, project_root))
    providers = attempt(lambda: factory.build_providers(cfg, catalog)) if catalog is not None else None
    if catalog is not None and providers is not None:
        attempt(lambda: factory.require_management_provider(cfg, providers))
        attempt(lambda: factory.build_router(cfg, catalog, set(providers)))
    attempt(lambda: factory.require_sandbox(cfg))
    if cfg.messenger.type == MESSENGER_DISCORD:
        from src.messaging.discord_transport import require_guild, require_token  # needs the discord package

        attempt(lambda: require_guild(cfg.messenger.discord))
        attempt(lambda: require_token(cfg.messenger.discord))
    return found


async def login_warning(cfg: AdwConfig, run: ProgramRunner = run_program) -> Diagnosis | None:
    """``claude_code_login`` when a provider of kind ``claude_code`` is enabled and its CLI reports that it has
    no credential (``claude auth status``: exit code 1 and ``authMethod`` ``none``, as its CLI reference
    documents, https://code.claude.com/docs/en/cli-reference, read 2026-12-22). Any other answer (an older CLI
    without the command, a timeout, another exit code) is no verdict: None."""
    for name, provider in cfg.models.providers.items():
        cli = claude_cli(provider.cli_path) if provider.enabled and provider.kind == KIND_CLAUDE_CODE else None
        if cli is None:
            continue
        try:
            code, output = await run([cli, *_STATUS_ARGS], _STATUS_TIMEOUT)
            state = json.loads(output) if code == _NOT_LOGGED_IN_EXIT else None
        except (OSError, ValueError) as exc:
            log.debug("the login state of provider %s could not be read: %s", name, exc)
            continue
        if isinstance(state, dict) and state.get(_AUTH_METHOD) == _NO_AUTH:
            return Diagnosis(CLAUDE_CODE_LOGIN, text=f"claude auth status: {_AUTH_METHOD} {_NO_AUTH}")
    return None

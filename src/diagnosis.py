"""Diagnosis of a failure whose cause is outside ADW: what happened, in the operator's words, and the remedies
the operator may choose (an outdated Claude Code, a missing login, a Discord setting, a repository without a
commit).

Nothing here runs a command, reads a file or calls a service. ``diagnose`` reads an exception and its causes,
``describe`` turns a diagnosis into what the page shows, and ``src/desktop/remedies.py`` carries out the remedy
the operator picked. The wording of Claude Code's errors that the rules match is the one of its error reference
(https://code.claude.com/docs/en/errors, read 2026-12-22).
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from src.agents.executor import ProviderExhausted, ProviderUnavailable
from src.errors import SetupError
from src.i18n import t
from src.llm.base import (
    SCOPE_MODEL,
    LLMError,
    ProviderExhaustedError,
    RefusalError,
    TransientLLMError,
    TurnLimitError,
)
from src.problems import (
    CLAUDE_CODE_BELOW_POLICY,
    CLAUDE_CODE_LOGIN,
    CLAUDE_CODE_MISSING,
    CLAUDE_CODE_OUTDATED,
    CLAUDE_UNAVAILABLE,
    CLI_PATH_INVALID,
    DISCORD_GUILD_UNREACHABLE,
    DISCORD_INTENT_DISABLED,
    DISCORD_TOKEN_MISSING,
    DISCORD_TOKEN_REJECTED,
    DOCKER_MISSING,
    GIT_MISSING,
    MANAGEMENT_MODEL_INVALID,
    MODEL_UNAVAILABLE,
    PROVIDER_BUSY,
    PROVIDER_REJECTED,
    REPO_WITHOUT_COMMIT,
)

# Remedies the application carries out (``src/desktop/remedies.py``), by the id the page sends back.
CLAUDE_UPDATE = "claude_update"
DISCORD_ENABLE_INTENT = "discord_enable_intent"
GIT_FIRST_COMMIT = "git_first_commit"
OPEN_CLAUDE_INSTALL = "open_claude_install"
OPEN_DISCORD_PORTAL = "open_discord_portal"
OPEN_GIT_DOWNLOAD = "open_git_download"
RETRY = "retry"  # dispatch the stopped messages again
RESTART = "restart"  # start the runtime again
RECHECK = "recheck"  # run the checks before a start again

# Where a problem is shown: decides the action that closes its list (try the work, the start or the check again).
AT_RUN = "run"  # a message of a run stopped
AT_START = "start"  # the runtime did not start
AT_CHECK = "check"  # a check before the start found it; the runtime runs
AT_NEW_RUN = "new_run"  # a run cannot be started

# Keys of ``Diagnosis.values``.
INSTALLED = "installed"  # version of the Claude Code on this machine
REQUIRED = "required"  # version the request needs
MODEL = "model"
PROVIDER = "provider"
_VALUE_KEYS = (INSTALLED, REQUIRED, MODEL, PROVIDER)
_VALUE_CHARS = 80  # of a value kept in a record

_ACTION_KEY = "diagnosis.actions.{name}.{text}"  # the texts of a remedy button
_RULE_KEY = "diagnosis.rules.{code}.{text}"  # the texts of a problem
_CAUSE_DEPTH = 8  # exceptions of a ``__cause__`` chain that are read
_CLI_NOT_FOUND = "CLINotFoundError"  # claude-agent-sdk's error for a missing CLI (an optional package: by name)
# How a turn of the agent itself ended, not a failed model call. The Claude Code provider words a session that
# ran out of turns from the session's result, which may hold what the agent wrote last.
_TURN_OUTCOMES = (TurnLimitError, RefusalError)
_VERSION = r"\d+(?:\.\d+){1,3}"
_MODEL_ID = r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]*"


@dataclass(frozen=True)
class Action:
    """One remedy button. Its texts are ``diagnosis.actions.<name>`` of the catalogs (``src/i18n.py``): ``label``,
    ``tip`` and, for an action that ``asks``, ``confirm`` (what the operator confirms before the application
    carries the action out) and ``busy`` (the label of the button while the remedy runs). ``href`` opens a page
    of the dashboard instead."""

    id: str
    name: str = ""  # of its texts: the id unless given
    asks: bool = False
    href: str | None = None

    def shown(self) -> dict[str, Any]:
        """The action as the page shows it, in the language of the program."""
        def text(which: str, wanted: bool = True) -> str | None:
            return t(_ACTION_KEY.format(name=self.name or self.id, text=which)) if wanted else None

        return {"id": self.id, "label": text("label"), "tip": text("tip"), "confirm": text("confirm", self.asks),
                "busy": text("busy", self.asks), "href": self.href}


@dataclass(frozen=True)
class _Rule:
    """A problem the page names. Its texts are ``diagnosis.rules.<code>``: ``title`` and the sentences named by
    ``causes``, tried in order: the first whose ``{{placeholders}}`` the diagnosis has values for. When none fits
    (or none is given) the error's own text is the cause."""

    causes: tuple[str, ...] = ()
    actions: tuple[Action, ...] = ()
    needs_operator: bool = True  # False: a later attempt may succeed on its own


@dataclass(frozen=True)
class Diagnosis:
    """A problem found in a failure. ``values`` are the facts read from it (versions, the model); ``text`` is
    the error itself."""

    code: str
    values: Mapping[str, str] = field(default_factory=dict)
    text: str = ""

    @property
    def needs_operator(self) -> bool:
        """Whether repeating the failed work gives the same failure until the operator acts."""
        return _RULES[self.code].needs_operator

    def record(self) -> dict[str, Any]:
        """What a message of the run's history stores: ``describe_record`` reads it back."""
        return {"code": self.code, "values": dict(self.values)}

    def describe(self, stage: str) -> dict[str, Any]:
        """What the page shows: ``title``, ``cause``, ``detail`` (the error itself) and ``actions``."""
        rule = _RULES[self.code]
        return {"code": self.code, "title": t(_RULE_KEY.format(code=self.code, text="title")),
                "cause": _cause(self.code, self.values, self.text), "detail": self.text,
                "actions": [a.shown() for a in (*rule.actions, *_closing(stage))]}


def describe_record(record: Any, text: str = "", *, stage: str = AT_RUN) -> dict[str, Any] | None:
    """``Diagnosis.describe`` for a stored ``Diagnosis.record``; None when it is not one this version knows."""
    if not isinstance(record, Mapping) or record.get("code") not in _RULES:
        return None
    values = record.get("values")
    kept = {k: str(values[k])[:_VALUE_CHARS] for k in _VALUE_KEYS
            if isinstance(values, Mapping) and isinstance(values.get(k), str)}
    return Diagnosis(str(record["code"]), kept, text).describe(stage)


def describe_unnamed(text: str, stage: str) -> dict[str, Any]:
    """What the page shows for a failure no rule names: its own text and the closing action of ``stage``."""
    return {"code": None, "title": text, "cause": "", "detail": "",
            "actions": [a.shown() for a in _closing(stage)]}


def diagnose(exc: BaseException) -> Diagnosis | None:
    """The problem behind ``exc`` (the exception or one of its causes), or None when no rule names it."""
    chain = list(_causes(exc))
    text = str(exc)
    for error in chain:
        if isinstance(error, SetupError) and error.problem in _RULES:
            return Diagnosis(error.problem, text=str(error))
    if any(type(error).__name__ == _CLI_NOT_FOUND for error in chain):
        return Diagnosis(CLAUDE_CODE_MISSING, text=text)
    named = {key: value for key in (MODEL, PROVIDER) if (value := _attribute(chain, key))}
    # only what a provider reported is matched: the text of an agent's own work never names a problem
    reported = [str(error) for error in chain
                if isinstance(error, LLMError) and not isinstance(error, _TURN_OUTCOMES)]
    for code, pattern in _TEXT_RULES:
        for message in reported:
            if found := pattern.search(message):
                return Diagnosis(code, named | {k: v for k, v in found.groupdict().items() if v}, text)
    for error in chain:
        if isinstance(error, (ProviderExhausted, ProviderExhaustedError)):
            return Diagnosis(MODEL_UNAVAILABLE if error.scope == SCOPE_MODEL else PROVIDER_REJECTED, named, text)
    if any(isinstance(error, (ProviderUnavailable, TransientLLMError)) for error in chain):
        return Diagnosis(PROVIDER_BUSY, named, text)
    return None


def _causes(exc: BaseException) -> Iterator[BaseException]:
    seen: BaseException | None = exc
    for _ in range(_CAUSE_DEPTH):
        if seen is None:
            return
        yield seen
        seen = seen.__cause__


def _attribute(chain: list[BaseException], name: str) -> str | None:
    """The first non-empty string attribute ``name`` of the chain (the executor's errors name the provider
    and the model that failed)."""
    for error in chain:
        value = getattr(error, name, None)
        if isinstance(value, str) and value:
            return value[:_VALUE_CHARS]
    return None


def _cause(code: str, values: Mapping[str, str], text: str) -> str:
    for name in _RULES[code].causes:
        try:
            return t(_RULE_KEY.format(code=code, text=name), **values)
        except KeyError:  # a sentence that names a value this diagnosis does not have
            continue
    return text


def _closing(stage: str) -> tuple[Action, ...]:
    if stage == AT_RUN:
        return (Action(RETRY),)
    if stage == AT_START:
        return (Action(RESTART),)
    if stage == AT_CHECK:
        return (Action(RECHECK),)
    return ()


def _settings(group: str, name: str = "") -> Action:
    return Action(f"settings_{group}", name, href=f"#/settings/{group}")


_SECRETS = _settings("secrets")
_MODELS = _settings("models")
_CHANGE_MODEL = _settings("models", "change_model")
_MESSENGER = _settings("messenger")
_TOOLS = _settings("tools")
_UPDATE = Action(CLAUDE_UPDATE, asks=True)
_ENABLE_INTENT = Action(DISCORD_ENABLE_INTENT, asks=True)
_FIRST_COMMIT = Action(GIT_FIRST_COMMIT, asks=True)
_CLAUDE_INSTALL = Action(OPEN_CLAUDE_INSTALL)
_DISCORD_PORTAL = Action(OPEN_DISCORD_PORTAL)
_GIT_DOWNLOAD = Action(OPEN_GIT_DOWNLOAD)

_STATED = ("cause",)  # one sentence that needs no value
_VALUED = ("cause", "cause_plain")  # a sentence with the values read from the failure, else one without
_RULES: dict[str, _Rule] = {
    CLAUDE_CODE_OUTDATED: _Rule(_VALUED, (_UPDATE, _CHANGE_MODEL)),
    CLAUDE_CODE_BELOW_POLICY: _Rule(_VALUED, (_UPDATE,)),
    CLAUDE_CODE_MISSING: _Rule(_STATED, (_CLAUDE_INSTALL, _MODELS)),
    CLAUDE_CODE_LOGIN: _Rule(_STATED),
    MODEL_UNAVAILABLE: _Rule(_VALUED, (_CHANGE_MODEL,)),
    PROVIDER_REJECTED: _Rule(_VALUED, (_SECRETS,)),
    PROVIDER_BUSY: _Rule(_STATED, needs_operator=False),
    DISCORD_TOKEN_MISSING: _Rule(_STATED, (_SECRETS,)),
    DISCORD_TOKEN_REJECTED: _Rule(_STATED, (_SECRETS, _DISCORD_PORTAL)),
    DISCORD_INTENT_DISABLED: _Rule(_STATED, (_ENABLE_INTENT, _DISCORD_PORTAL)),
    DISCORD_GUILD_UNREACHABLE: _Rule(actions=(_MESSENGER,)),
    MANAGEMENT_MODEL_INVALID: _Rule(actions=(_MODELS,)),
    CLAUDE_UNAVAILABLE: _Rule(actions=(_SECRETS, _MODELS)),
    CLI_PATH_INVALID: _Rule(actions=(_MODELS,)),
    DOCKER_MISSING: _Rule(actions=(_TOOLS,)),
    GIT_MISSING: _Rule(actions=(_GIT_DOWNLOAD,)),
    REPO_WITHOUT_COMMIT: _Rule(_STATED, (_FIRST_COMMIT,)),
}

# What Claude Code reports, in the wording of its error reference. The first match names the problem, so a rule
# for a narrower case stands before the one that also matches it.
_TEXT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (CLAUDE_CODE_OUTDATED, re.compile(
        rf"Claude Code (?P<installed>{_VERSION}) does not support this model; "
        rf"version (?P<required>{_VERSION}) or newer is required")),
    (CLAUDE_CODE_BELOW_POLICY, re.compile(
        rf"Claude Code (?P<required>{_VERSION}) or later is required for your organization\. "
        rf"You're on (?P<installed>{_VERSION})")),
    (CLAUDE_CODE_BELOW_POLICY, re.compile(r"older than the minimum version required by your organization's policy")),
    (CLAUDE_CODE_OUTDATED, re.compile(r"claude_code_version_too_old")),
    (MODEL_UNAVAILABLE, re.compile(rf"There's an issue with the selected model(?: \((?P<model>{_MODEL_ID})\))?")),
    (MODEL_UNAVAILABLE, re.compile(r"\bmodel_not_found\b")),
    (PROVIDER_REJECTED, re.compile(r"Credit balance (?:is )?too low")),
    (PROVIDER_REJECTED, re.compile(r"Invalid API key")),
    (CLAUDE_CODE_LOGIN, re.compile(
        r"Not logged in|Login expired|Please run /login|Failed to authenticate|OAuth token revoked"
        r"|\bauthentication_failed\b|does not have access to Claude")),
    (CLAUDE_CODE_LOGIN, re.compile(r"claude code\b.*API Error: 401", re.DOTALL)),
)

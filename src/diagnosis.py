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
from dataclasses import asdict, dataclass, field
from typing import Any

from src.agents.executor import ProviderExhausted, ProviderUnavailable
from src.errors import SetupError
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

_CAUSE_DEPTH = 8  # exceptions of a ``__cause__`` chain that are read
_CLI_NOT_FOUND = "CLINotFoundError"  # claude-agent-sdk's error for a missing CLI (an optional package: by name)
# How a turn of the agent itself ended, not a failed model call. The Claude Code provider words a session that
# ran out of turns from the session's result, which may hold what the agent wrote last.
_TURN_OUTCOMES = (TurnLimitError, RefusalError)
_VERSION = r"\d+(?:\.\d+){1,3}"
_MODEL_ID = r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]*"


@dataclass(frozen=True)
class Action:
    """One remedy button. ``href`` opens a page of the dashboard; an action without it is carried out by the
    application once the operator has confirmed ``confirm`` (None: carried out without a question)."""

    id: str
    label: str
    tip: str
    confirm: str | None = None
    busy: str | None = None  # label of the button while the remedy runs
    href: str | None = None


@dataclass(frozen=True)
class _Rule:
    title: str
    # Sentences for the operator, tried in order: the first whose ``{placeholders}`` the diagnosis has values
    # for. When none fits (or none is given) the error's own text is the cause.
    causes: tuple[str, ...] = ()
    actions: tuple[Action, ...] = ()
    needs_operator: bool = True  # False: a later attempt may succeed on its own
    retry_when: str = "문제를 직접 해결한 뒤에 사용한다."  # second sentence of the retry button's tooltip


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
        return {"code": self.code, "title": rule.title, "cause": _cause(rule, self.values, self.text),
                "detail": self.text, "actions": [asdict(a) for a in (*rule.actions, *_closing(rule, stage))]}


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
            "actions": [asdict(a) for a in _closing(_UNNAMED, stage)]}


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


def _cause(rule: _Rule, values: Mapping[str, str], text: str) -> str:
    for sentence in rule.causes:
        try:
            return sentence.format_map(values)
        except KeyError:
            continue
    return text


def _closing(rule: _Rule, stage: str) -> tuple[Action, ...]:
    if stage == AT_RUN:
        return (Action(RETRY, "다시 시도", f"멈춘 작업을 다시 시도한다. {rule.retry_when}"),)
    if stage == AT_START:
        return (Action(RESTART, "다시 시작", "런타임을 다시 시작한다."),)
    if stage == AT_CHECK:
        return (Action(RECHECK, "다시 확인", "문제가 해결되었는지 다시 확인한다."),)
    return ()


def _settings(group: str, label: str, tip: str) -> Action:
    return Action(f"settings_{group}", label, tip, href=f"#/settings/{group}")


_SECRETS = _settings("secrets", "API 키·토큰 설정 열기",
                     "설정의 'API 키·토큰' 화면을 연다. 키나 토큰을 새로 저장할 때 사용한다.")
_MODELS = _settings("models", "모델 설정 열기",
                    "설정의 모델 화면을 연다. Management 모델이나 모델을 제공하는 서비스를 변경할 때 사용한다.")
_CHANGE_MODEL = _settings("models", "모델 변경", "설정 화면에서 Management 모델을 다른 모델로 변경한다.")
_MESSENGER = _settings("messenger", "메신저 설정 열기",
                       "설정의 메신저 화면을 연다. Discord 서버 id를 확인하거나 변경할 때 사용한다.")
_TOOLS = _settings("tools", "도구 설정 열기",
                   "설정의 도구 화면을 연다. 명령의 실행 위치나 docker 프로그램의 경로를 변경할 때 사용한다.")
_UPDATE = Action(
    CLAUDE_UPDATE, "Claude Code 업데이트", "이 PC에서 claude update 명령을 실행한다. 끝나면 멈춘 작업을 다시 시도한다.",
    confirm="이 PC의 Claude Code를 최신 버전으로 업데이트합니다.\n업데이트가 끝나면 멈춘 작업을 다시 시도합니다.",
    busy="업데이트하는 중")
_ENABLE_INTENT = Action(
    DISCORD_ENABLE_INTENT, "권한 켜기",
    "저장된 봇 토큰으로 Discord에 요청하여 Message Content Intent를 켠다. 끝나면 런타임을 다시 시작한다.",
    confirm="Discord에 이 봇의 Message Content Intent를 켜도록 요청합니다.\n끝나면 런타임을 다시 시작합니다.",
    busy="권한을 켜는 중")
_FIRST_COMMIT = Action(
    GIT_FIRST_COMMIT, "첫 커밋 만들기", "파일을 변경하지 않는 빈 커밋을 하나 만든다.",
    confirm="이 저장소에 빈 커밋을 하나 만듭니다. 파일은 변경하지 않습니다.", busy="커밋을 만드는 중")
_CLAUDE_INSTALL = Action(OPEN_CLAUDE_INSTALL, "설치 안내 열기", "기본 브라우저에서 Claude Code 설치 안내 페이지를 연다.")
_DISCORD_PORTAL = Action(
    OPEN_DISCORD_PORTAL, "Discord 개발자 포털 열기",
    "기본 브라우저에서 Discord 개발자 포털을 연다. 봇 토큰을 다시 발급받거나 Message Content Intent를 직접 켤 때 사용한다.")
_GIT_DOWNLOAD = Action(OPEN_GIT_DOWNLOAD, "Git 설치 페이지 열기", "기본 브라우저에서 Git 설치 페이지를 연다.")

_UNNAMED = _Rule("")  # stands for a failure no rule names: only the closing action of its stage
_RULES: dict[str, _Rule] = {
    CLAUDE_CODE_OUTDATED: _Rule(
        "Claude Code 버전이 낮습니다",
        ("이 PC에 설치된 Claude Code는 {installed}입니다. 이 모델을 사용하려면 {required} 이상이 필요합니다.",
         "이 PC에 설치된 Claude Code가 이 모델을 지원하지 않습니다. 더 높은 버전이 필요합니다."),
        (_UPDATE, _CHANGE_MODEL), retry_when="Claude Code를 직접 업데이트한 뒤에 사용한다."),
    CLAUDE_CODE_BELOW_POLICY: _Rule(
        "Claude Code 버전이 조직의 최소 버전보다 낮습니다",
        ("이 PC에 설치된 Claude Code는 {installed}입니다. 소속 조직의 정책은 {required} 이상을 요구합니다.",
         "이 PC에 설치된 Claude Code가 소속 조직의 정책이 요구하는 최소 버전보다 낮습니다."),
        (_UPDATE,), retry_when="Claude Code를 직접 업데이트한 뒤에 사용한다."),
    CLAUDE_CODE_MISSING: _Rule(
        "Claude Code를 찾을 수 없습니다",
        ("이 PC에서 claude 프로그램을 찾지 못했습니다. Claude Code를 설치하세요. 설치했는데도 찾지 못하면 설정의 모델 "
         "화면에서 'claude CLI 경로'에 프로그램의 위치를 적으세요.",),
        (_CLAUDE_INSTALL, _MODELS), retry_when="Claude Code를 설치한 뒤에 사용한다."),
    CLAUDE_CODE_LOGIN: _Rule(
        "Claude Code 로그인이 필요합니다",
        ("Claude Code에 로그인되어 있지 않거나 로그인이 만료되어 에이전트가 모델을 호출하지 못합니다. 명령 프롬프트에서 "
         "claude auth login을 실행해 로그인하세요.",),
        retry_when="로그인한 뒤에 사용한다."),
    MODEL_UNAVAILABLE: _Rule(
        "선택한 모델을 사용할 수 없습니다",
        ("이 계정으로는 모델({model})을 사용할 수 없습니다. 모델 이름이 잘못되었거나 계정에 사용 권한이 없을 때 발생합니다.",
         "이 계정으로는 선택한 모델을 사용할 수 없습니다. 모델 이름이 잘못되었거나 계정에 사용 권한이 없을 때 발생합니다."),
        (_CHANGE_MODEL,), retry_when="계정의 사용 권한을 확인한 뒤에 사용한다."),
    PROVIDER_REJECTED: _Rule(
        "모델 서비스가 API 키나 계정을 거부했습니다",
        ("모델 서비스({provider})가 요청을 거부했습니다. API 키가 잘못되었거나 만료되었을 때, 또는 계정의 크레딧이 "
         "소진되었을 때 발생합니다.",
         "모델 서비스가 요청을 거부했습니다. API 키가 잘못되었거나 만료되었을 때, 또는 계정의 크레딧이 소진되었을 때 "
         "발생합니다."),
        (_SECRETS,), retry_when="API 키를 다시 저장하거나 크레딧을 충전한 뒤에 사용한다."),
    PROVIDER_BUSY: _Rule(
        "모델 서비스가 응답하지 않습니다",
        ("서버 과부하나 네트워크 문제로 모델 호출이 여러 번 실패했습니다.",),
        needs_operator=False),
    DISCORD_TOKEN_MISSING: _Rule(
        "Discord 봇 토큰이 없습니다",
        ("Discord에 연결하려면 봇 토큰이 필요합니다. 설정의 'API 키·토큰'에서 봇 토큰을 저장하세요.",),
        (_SECRETS,)),
    DISCORD_TOKEN_REJECTED: _Rule(
        "Discord가 봇 토큰을 거부했습니다",
        ("저장된 봇 토큰이 잘못되었거나 다시 발급되어 사용할 수 없습니다. Discord 개발자 포털의 Bot 메뉴에서 토큰을 다시 "
         "발급받아 설정의 'API 키·토큰'에 저장하세요.",),
        (_SECRETS, _DISCORD_PORTAL)),
    DISCORD_INTENT_DISABLED: _Rule(
        "Discord 봇의 '메시지 내용 읽기' 권한이 꺼져 있습니다",
        ("봇이 메시지를 읽으려면 Discord의 Message Content Intent 설정이 켜져 있어야 합니다.",),
        (_ENABLE_INTENT, _DISCORD_PORTAL)),
    DISCORD_GUILD_UNREACHABLE: _Rule("Discord 서버에 접근할 수 없습니다", actions=(_MESSENGER,)),
    MANAGEMENT_MODEL_INVALID: _Rule("Management 모델 설정이 올바르지 않습니다", actions=(_MODELS,)),
    CLAUDE_UNAVAILABLE: _Rule("Claude를 사용할 준비가 되지 않았습니다", actions=(_SECRETS, _MODELS)),
    DOCKER_MISSING: _Rule("Docker를 찾을 수 없습니다", actions=(_TOOLS,)),
    GIT_MISSING: _Rule("git을 사용할 수 없습니다", actions=(_GIT_DOWNLOAD,)),
    REPO_WITHOUT_COMMIT: _Rule(
        "이 저장소에는 아직 커밋이 없습니다",
        ("run은 기준 브랜치의 커밋에서 작업 브랜치를 만들기 때문에 커밋이 하나 이상 필요합니다.",),
        (_FIRST_COMMIT,)),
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

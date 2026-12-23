"""Diagnosis of failures caused outside ADW: which problem an exception names, what the page shows for it and
which remedies it offers. The matched texts are the ones of Claude Code's error reference
(https://code.claude.com/docs/en/errors, read 2026-12-22)."""

from __future__ import annotations

import pytest

from src import problems
from src.agents.executor import AgentError, ProviderExhausted, ProviderUnavailable, TurnLimitReached
from src.config import AdwConfig
from src.dashboard.settings import form_sections
from src.diagnosis import (
    AT_CHECK,
    AT_NEW_RUN,
    AT_RUN,
    AT_START,
    CLAUDE_UPDATE,
    DISCORD_ENABLE_INTENT,
    GIT_FIRST_COMMIT,
    OPEN_CLAUDE_INSTALL,
    OPEN_DISCORD_PORTAL,
    RECHECK,
    RESTART,
    RETRY,
    Diagnosis,
    describe_record,
    diagnose,
)
from src.errors import SetupError
from src.gitops.service import GitError
from src.llm.base import (
    SCOPE_MODEL,
    LLMError,
    ProviderExhaustedError,
    RefusalError,
    TransientLLMError,
    TurnLimitError,
)

_TOOLTIP_MAX_CHARS = 120  # a tooltip is one or two short sentences
_OUTDATED = ("claude code error_during_execution: ['API Error: 400 Claude Code 2.1.251 does not support this model; "
             "version 2.1.290 or newer is required. Run 'claude update', or update the Claude desktop app, then try again.']")
_CODES = sorted(value for name, value in vars(problems).items() if name.isupper())


def _agent_failure(text: str, error: type[LLMError] = LLMError) -> AgentError:
    """The executor's error for a turn its provider failed with ``text``."""
    try:
        raise AgentError(f"director failed: {text}") from error(text)
    except AgentError as exc:
        return exc


def _ids(shown: dict) -> list[str]:
    return [action["id"] for action in shown["actions"]]


def test_an_outdated_claude_code_is_named_with_both_versions_and_its_remedies():
    """The failure this feature started from: the message was retried three times and then left as a raw English
    error, although no retry could succeed."""
    found = diagnose(_agent_failure(_OUTDATED))
    assert found is not None and found.code == problems.CLAUDE_CODE_OUTDATED and found.needs_operator
    assert found.values == {"installed": "2.1.251", "required": "2.1.290"}
    shown = found.describe(AT_RUN)
    assert shown["title"] == "Claude Code 버전이 낮습니다"
    assert shown["cause"] == ("이 PC에 설치된 Claude Code는 2.1.251입니다. 이 모델을 사용하려면 2.1.290 이상이 "
                              "필요합니다.")
    assert _ids(shown) == [CLAUDE_UPDATE, "settings_models", RETRY]
    assert shown["detail"].startswith("director failed: claude code") and "2.1.290" in shown["detail"]
    update = shown["actions"][0]
    assert update["confirm"] and update["busy"] and update["href"] is None
    assert shown["actions"][1]["href"] == "#/settings/models" and shown["actions"][1]["confirm"] is None


def test_an_organization_minimum_version_offers_the_update_but_no_model_change():
    found = diagnose(_agent_failure("claude code error: API Error: 400 Claude Code 2.1.285 or later is required for "
                                    "your organization. You're on 2.1.240. Run 'claude update', then try again."))
    assert found is not None and found.code == problems.CLAUDE_CODE_BELOW_POLICY
    assert found.values == {"installed": "2.1.240", "required": "2.1.285"}
    shown = found.describe(AT_RUN)
    assert "2.1.240" in shown["cause"] and "2.1.285" in shown["cause"] and _ids(shown) == [CLAUDE_UPDATE, RETRY]


@pytest.mark.parametrize(("text", "code"), [
    ("Claude Code 2.1.100 is older than the minimum version required by your organization's policy",
     problems.CLAUDE_CODE_BELOW_POLICY),
    ("request failed (claude_code_version_too_old)", problems.CLAUDE_CODE_OUTDATED),
])
def test_a_version_error_without_version_numbers_is_worded_without_them(text, code):
    found = diagnose(_agent_failure(text))
    assert found is not None and found.code == code and found.values == {}
    cause = found.describe(AT_RUN)["cause"]
    assert cause and "{" not in cause and cause != found.text


@pytest.mark.parametrize("text", [
    "Not logged in · Please run /login",
    "Login expired · Please run /login",
    "Failed to authenticate: OAuth session expired and could not be refreshed",
    "Failed to authenticate: OAuth token revoked. Please log in again or contact your administrator.",
    "Failed to authenticate. API Error: 401 OAuth access token has expired",
    "Please run /login · API Error: 401 Invalid authentication credentials",
    "OAuth token revoked · Please run /login",
    "Your account does not have access to Claude. Please login again or contact your administrator.",
    "claude code error_during_execution: ['API Error: 401 {\"type\":\"error\"}']",
])
def test_a_missing_or_expired_claude_code_login_is_named(text):
    """Claude Code reports a rejected login as a retryable failure (``TransientLLMError``): the login rule
    stands before the one for an overloaded provider."""
    found = diagnose(_agent_failure(f"claude code error: {text}", TransientLLMError))
    assert found is not None and found.code == problems.CLAUDE_CODE_LOGIN and found.needs_operator
    shown = found.describe(AT_RUN)
    assert "claude auth login" in shown["cause"] and _ids(shown) == [RETRY]


def test_a_missing_claude_program_is_named_by_the_sdk_error_behind_the_failure():
    class CLINotFoundError(Exception):  # claude_agent_sdk's class, matched by name (an optional package)
        pass

    try:
        try:
            try:
                raise CLINotFoundError("Claude Code not found. Install with: npm install -g @anthropic-ai/claude-code")
            except CLINotFoundError as missing:
                raise TransientLLMError(f"claude code session failed (CLINotFoundError): {missing}") from missing
        except TransientLLMError as transient:
            raise ProviderUnavailable(f"provider anthropic kept failing: {transient}", "anthropic") from transient
    except ProviderUnavailable as exc:
        found = diagnose(exc)
    assert found is not None and found.code == problems.CLAUDE_CODE_MISSING and found.needs_operator
    shown = found.describe(AT_RUN)
    assert "claude CLI 경로" in shown["cause"] and _ids(shown) == [OPEN_CLAUDE_INSTALL, "settings_models", RETRY]
    assert _ids(found.describe(AT_START)) == [OPEN_CLAUDE_INSTALL, "settings_models", RESTART]


def test_a_model_the_account_cannot_use_is_named_with_the_model():
    found = diagnose(_agent_failure("claude code error: There's an issue with the selected model (claude-fable-5-2). "
                                    "It may not exist or you may not have access to it."))
    assert found is not None and found.code == problems.MODEL_UNAVAILABLE and found.values == {"model": "claude-fable-5-2"}
    shown = found.describe(AT_RUN)
    assert "모델(claude-fable-5-2)을 사용할 수 없습니다" in shown["cause"] and _ids(shown) == ["settings_models", RETRY]
    bare = diagnose(_agent_failure("claude code error: There's an issue with the selected model"))
    assert bare is not None and bare.code == problems.MODEL_UNAVAILABLE and "선택한 모델" in bare.describe(AT_RUN)["cause"]


def test_an_exhausted_provider_is_named_by_its_scope_with_the_provider_and_model_of_the_failed_turn():
    def exhausted(scope: str | None) -> ProviderExhausted:
        cause = ProviderExhaustedError("Error code: 401 - invalid x-api-key", **({"scope": scope} if scope else {}))
        try:
            raise ProviderExhausted(f"worker: {cause}", "openai", "gpt-x", cause.scope) from cause
        except ProviderExhausted as exc:
            return exc

    rejected = diagnose(exhausted(None))
    assert rejected is not None and rejected.code == problems.PROVIDER_REJECTED
    assert rejected.values == {"provider": "openai", "model": "gpt-x"}
    shown = rejected.describe(AT_RUN)
    assert "모델 서비스(openai)가 요청을 거부했습니다" in shown["cause"] and _ids(shown) == ["settings_secrets", RETRY]
    model = diagnose(exhausted(SCOPE_MODEL))
    assert model is not None and model.code == problems.MODEL_UNAVAILABLE
    assert "모델(gpt-x)" in model.describe(AT_RUN)["cause"]


@pytest.mark.parametrize("text", [
    "Credit balance is too low",
    "Credit balance too low · Add funds: https://platform.claude.com/settings/billing",
    "Invalid API key · Fix external API key",
])
def test_a_refused_key_or_an_empty_credit_balance_points_at_the_saved_keys(text):
    found = diagnose(_agent_failure(f"claude code error: {text}", TransientLLMError))
    assert found is not None and found.code == problems.PROVIDER_REJECTED
    assert _ids(found.describe(AT_RUN)) == ["settings_secrets", RETRY]


def test_a_provider_that_keeps_failing_is_worded_but_needs_no_operator():
    found = diagnose(_agent_failure("503 overloaded", TransientLLMError))
    assert found is not None and found.code == problems.PROVIDER_BUSY and not found.needs_operator
    assert "서버 과부하나 네트워크 문제" in found.describe(AT_RUN)["cause"]


def test_a_setup_error_names_its_problem_and_its_own_text_is_the_cause_where_the_rule_words_none():
    worded = diagnose(SetupError("봇이 메시지 내용을 읽도록 허용되어 있지 않습니다.", problem=problems.DISCORD_INTENT_DISABLED))
    assert worded is not None and worded.code == problems.DISCORD_INTENT_DISABLED
    shown = worded.describe(AT_START)
    assert shown["title"] == "Discord 봇의 '메시지 내용 읽기' 권한이 꺼져 있습니다" and "Message Content Intent" in shown["cause"]
    assert _ids(shown) == [DISCORD_ENABLE_INTENT, OPEN_DISCORD_PORTAL, RESTART]
    own = diagnose(SetupError("설정한 Discord 서버를 찾을 수 없습니다.", problem=problems.DISCORD_GUILD_UNREACHABLE))
    assert own is not None and own.describe(AT_START)["cause"] == "설정한 Discord 서버를 찾을 수 없습니다."
    assert _ids(own.describe(AT_START)) == ["settings_messenger", RESTART]
    assert diagnose(SetupError("설정 파일을 읽을 수 없습니다.")) is None
    assert diagnose(SetupError("?", problem="a-code-of-another-version")) is None


@pytest.mark.parametrize("exc", [
    AgentError("worker failed: the test printed 'Not logged in · Please run /login'"),
    GitError("git commit failed: Claude Code 2.1.251 does not support this model; version 2.1.290 or newer is required"),
    _agent_failure("400 the request body is not valid JSON"),
    RuntimeError("boom"),
])
def test_only_what_a_provider_reported_is_matched(exc):
    """The output of an agent's own work (a test log, a git message) can quote any of the matched texts; a
    failure is diagnosed only from the error of the model call itself."""
    assert diagnose(exc) is None


def _turn_limit(text: str) -> TurnLimitReached:
    """The executor's error for a session that Claude Code stopped at its turn limit with ``text``."""
    try:
        raise TurnLimitReached(f"worker did not submit a valid result within 40 turns ({text})") from TurnLimitError(text)
    except TurnLimitReached as exc:
        return exc


_LAST_WORDS = "claude code error_max_turns: The handler still returns Invalid API key for an expired token"


@pytest.mark.parametrize("exc", [_turn_limit(_LAST_WORDS), _agent_failure(_LAST_WORDS, RefusalError)])
def test_how_a_turn_ended_is_not_read_as_a_report_of_the_provider(exc):
    """The error of a session that ran out of turns is worded from the session's result, which may hold what the
    agent wrote last: a sentence about the code it works on must not stop the run as a refused key. The same
    text from a failed model call is still the provider's report."""
    assert diagnose(exc) is None
    assert diagnose(_agent_failure(_LAST_WORDS)).code == problems.PROVIDER_REJECTED


def test_the_closing_action_follows_the_place_the_problem_is_shown_at():
    found = Diagnosis(problems.CLAUDE_CODE_LOGIN)
    assert [_ids(found.describe(stage)) for stage in (AT_RUN, AT_START, AT_CHECK, AT_NEW_RUN)] == [
        [RETRY], [RESTART], [RECHECK], []]
    assert _ids(Diagnosis(problems.REPO_WITHOUT_COMMIT).describe(AT_NEW_RUN)) == [GIT_FIRST_COMMIT]


def test_a_stored_record_is_described_again_and_an_unknown_one_is_not():
    found = diagnose(_agent_failure(_OUTDATED))
    assert found is not None
    record = found.record()
    assert record == {"code": problems.CLAUDE_CODE_OUTDATED, "values": {"installed": "2.1.251", "required": "2.1.290"}}
    assert describe_record(record, found.text) == found.describe(AT_RUN)
    assert describe_record({"code": "a-code-of-another-version", "values": {}}) is None
    assert describe_record(None) is None and describe_record("claude_code_outdated") is None
    # values are read back as short strings of the known keys only: a record is data from the message history
    odd = describe_record({"code": problems.CLAUDE_CODE_OUTDATED,
                           "values": {"installed": 3, "required": "9" * 500, "other": "<b>"}})
    assert odd is not None and "{" not in odd["cause"] and "<b>" not in odd["cause"] and len(odd["cause"]) < 200
    assert describe_record({"code": problems.CLAUDE_CODE_OUTDATED, "values": "2.1.251"}) is not None


@pytest.mark.parametrize("code", _CODES)
def test_every_problem_has_a_title_a_cause_and_short_tooltips_in_plain_sentences(code):
    """The wording follows the rules of the dashboard: an error text is a polite Korean sentence with the cause
    and what to do, a tooltip is one or two short plain-form sentences, and a link opens an existing settings
    menu."""
    groups = {section["group"] for section in form_sections(AdwConfig())} | {"secrets"}
    values = {"installed": "2.1.251", "required": "2.1.290", "model": "claude-x", "provider": "anthropic"}
    for stage in (AT_RUN, AT_START, AT_CHECK, AT_NEW_RUN):
        for given in (values, {}):
            shown = Diagnosis(code, given, "원인을 설명하는 오류 문구입니다.").describe(stage)
            assert shown["title"] and not shown["title"].endswith(".")
            assert shown["cause"].endswith(("니다.", "세요.")) and "{" not in shown["cause"]
            for action in shown["actions"]:
                assert action["label"] and len(action["tip"]) <= _TOOLTIP_MAX_CHARS and action["tip"].endswith("다.")
                if action["href"] is not None:
                    assert action["href"].removeprefix("#/settings/") in groups and action["confirm"] is None
                if action["confirm"] is not None:
                    assert action["confirm"].endswith("니다.") and action["busy"]
            assert len({action["id"] for action in shown["actions"]}) == len(shown["actions"])

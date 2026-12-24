"""Editable configuration for the dashboard: the form is derived from ``AdwConfig``'s JSON schema (every
field, its type, choices and current value), and a submitted configuration is validated by the same
model before it is written to ``.adw/config.yaml``.

Secrets are not configuration: the file only names the environment variables (``api_key_env``,
``token_env``); their values live in ``src.secrets``.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from src.config import CONFIG_PATH, AdwConfig, default_providers
from src.explain import validation_problems
from src.llm.base import CLI_LOGIN_KINDS, KIND_FAKE
from src.secrets import SecretStore

# Korean labels and help texts by dotted path (the schema carries the English field names only). The page shows
# a help text as the hover tooltip of its label. A help text is written for an operator who knows nothing about
# the item: one or two short, plain sentences that say what it is and, where it matters, what to enter, with
# technical terms spelled out. Every item and every section has one.
_LABELS: dict[str, tuple[str, str]] = {
    "project": ("프로젝트 이름", "화면에 표시하는 이름이다. Discord 카테고리를 따로 정하지 않으면 이 이름의 카테고리에 채널을 만든다."),
    "messenger": ("메신저", "사용자와 에이전트가 메시지를 주고받는 방법을 정한다."),
    "messenger.type": ("메신저 종류", "discord는 Discord 서버에서 주고받는다. file은 Discord 없이 이 PC의 파일에 기록하고 이 화면에서 주고받는다. memory는 테스트 전용이다."),
    "messenger.discord": ("Discord", "메신저 종류가 discord일 때 사용하는 설정이다."),
    "messenger.discord.guild_id": ("서버(길드) id", "ADW가 사용할 Discord 서버의 고유 번호다. Discord에서 개발자 모드를 켜고 서버 이름을 우클릭하면 나오는 메뉴에서 ID를 복사한다."),
    "messenger.discord.token_env": ("봇 토큰 환경 변수 이름", "봇 토큰을 보관하는 항목의 이름이다. 토큰은 이 칸이 아니라 왼쪽 메뉴 'API 키·토큰'에 입력한다. 보통 변경하지 않는다."),
    "messenger.discord.category": ("카테고리", "이 프로젝트의 채널을 묶어 둘 Discord 카테고리 이름이다. 비워 두면 프로젝트 이름을 사용한다. 카테고리가 없으면 봇이 만든다."),
    "messenger.discord.control_channel": ("명령 채널", "사용자가 /adw 명령을 입력하는 채널의 이름이다. 채널이 없으면 봇이 만든다."),
    "messenger.discord.org_channel": ("조직 채널", "에이전트 조직의 변경을 논의하는 채널의 이름이다. 채널이 없으면 봇이 만든다."),
    "messenger.discord.runs_forum": ("run 포럼", "작업 한 건(run)마다 게시글이 하나씩 생기는 포럼 채널의 이름이다. 채널이 없으면 봇이 만든다."),
    "messenger.discord.dept_channel_prefix": ("부서 채널 접두어", "부서별 채널 이름의 앞부분이다. 뒤에 부서 id가 붙는다."),
    "messenger.discord.avatar_base_url": ("아바타 기본 URL", "에이전트의 프로필 그림을 모아 둔 주소다. 이 주소 아래의 '역할 이름.png' 그림을 사용한다. 비워도 된다."),
    "messenger.file": ("메시지 이력 파일", "메신저 종류가 file일 때 사용하는 설정이다. 작업 한 건(run)의 메시지를 파일 하나에 기록한다."),
    "messenger.file.dir": ("이력 디렉터리", "메시지 이력 파일을 저장할 폴더다. 비우면 사용자 폴더의 .adw/ledger 아래에 저장한다."),
    "messenger.file.fsync": ("레코드마다 fsync", "메시지를 기록할 때마다 디스크에 즉시 저장한다. 끄면 빨라지지만 정전 때 마지막 메시지가 사라질 수 있다."),
    "messenger.file.mirror": ("이력 미러", "메시지 이력의 사본을 원격 저장소에 올려 두는 기능이다. 이 PC의 디스크가 지워져도 이력을 되찾을 수 있다."),
    "messenger.file.mirror.enabled": ("미러 사용", "켜면 메시지 이력의 사본을 일정한 간격으로 원격 저장소에 올린다."),
    "messenger.file.mirror.branch": ("미러 브랜치", "사본을 올릴 브랜치의 이름이다. adw/로 시작해야 한다."),
    "messenger.file.mirror.interval_seconds": ("동기화 간격(초)", "사본을 올리는 간격이다. 10초 이상으로 정한다."),
    "messenger.file.mirror.push_branches": ("adw/* 브랜치도 push", "켜면 에이전트가 작업한 브랜치도 함께 올린다. 끄면 메시지 이력만 올린다."),
    "models": ("모델", "에이전트가 사용할 AI 모델과 모델을 제공하는 서비스를 정한다."),
    "models.management_model": ("Management 모델", "관리 역할 에이전트(Director, Division, HR)가 사용할 Claude 모델의 이름이다. 예: claude-opus-5-5"),
    "models.management_effort": ("Management effort", "관리 역할 에이전트가 답하기 전에 검토하는 깊이다. 높을수록 깊이 검토하지만 시간과 비용이 늘어난다."),
    "models.strategy": ("하위 계층 선택 전략", "부서와 팀 에이전트의 모델을 고르는 기준이다. cost_efficient는 가격, quality_first는 성능을 우선하고 balanced는 둘을 함께 본다."),
    "models.catalog_path": ("추가 카탈로그 경로", "기본 목록에 없는 모델을 등록하는 파일의 위치다. 비우면 프로젝트 폴더의 .adw/models.yaml을 사용한다."),
    "models.providers": ("프로바이더", "AI 모델을 제공하는 서비스의 목록이다. API 키가 없는 서비스는 사용하지 않는다. 기본 서비스(anthropic, openai, gemini)는 삭제할 수 없다."),
    "models.providers.*.kind": ("종류", "서비스에 접속하는 방식입니다.\n- claude_code: API 키 대신 Claude Code 로그인\n- codex: API 키 대신 Codex 로그인\n- antigravity: API 키 대신 Antigravity 로그인"),
    "models.providers.*.api_key_env": ("API 키 환경 변수", "API 키를 보관하는 항목의 이름이다. 키는 이 칸이 아니라 왼쪽 메뉴 'API 키·토큰'에 입력한다. 키가 필요 없는 서버는 비운다."),
    "models.providers.*.base_url": ("기본 URL", "서비스의 접속 주소다. 종류가 openai_compat인 서비스에 적는다. 예: https://api.deepseek.com"),
    "models.providers.*.cli_path": ("CLI 경로", "claude 또는 codex 또는 agy 프로그램의 위치입니다.\n비우면 자동으로 찾습니다."),
    "models.providers.*.max_tokens_param": ("max tokens 파라미터", "응답 길이 제한을 전달할 때 사용하는 이름이다. OpenAI는 max_completion_tokens, 그 밖의 호환 서버는 대부분 max_tokens다."),
    "models.providers.*.enabled": ("사용 여부", "true이면 이 서비스를 사용하고 false이면 사용하지 않는다."),
    "workflow": ("워크플로우", "작업을 진행하는 방식과 한도를 정한다."),
    "workflow.max_feedback_rounds": ("최대 FEEDBACK 라운드", "검토자가 같은 결과물에 수정을 요청(FEEDBACK)할 수 있는 횟수다. 0이면 제한하지 않는다."),
    "workflow.max_rejects": ("최대 REJECT 횟수", "검토자가 결과물을 반려(REJECT)하여 처음부터 다시 하게 할 수 있는 횟수다. 0이면 제한하지 않는다."),
    "workflow.max_agent_turns": ("에이전트 턴당 도구 루프 상한", "에이전트가 메시지 하나를 처리할 때 모델 호출과 도구 실행을 반복할 수 있는 최대 횟수다. 넘으면 그 처리는 실패한다."),
    "workflow.budget_usd": ("run 예산(USD)", "작업 한 건(run)에 사용할 수 있는 금액(미국 달러)이다. Claude Code 로그인(구독)으로 사용한 양은 계산하지 않으며, 넘으면 작업을 멈추고 사용자에게 추가 승인을 요청한다."),
    "workflow.max_parallel_llm": ("동시 LLM 호출 수", "AI 서비스 하나에 동시에 보내는 요청의 최대 개수다."),
    "workflow.auto_resume": ("시작 시 자동 재개", "런타임을 시작할 때 끝나지 않은 작업을 자동으로 이어서 진행한다. 메신저 종류가 discord이면 동작하지 않는다."),
    "workflow.retry_backoff_minutes": ("프로바이더 재시도 대기(분)", "AI 서비스가 계속 실패할 때 다음 시도까지 기다리는 시간(분)을 순서대로 적는다. 마지막 값은 반복해서 사용한다. 비우면 자동으로 다시 시도하지 않는다."),
    "workflow.max_handler_attempts": ("메시지 처리 시도 횟수", "에이전트가 메시지 처리에 실패했을 때 처음 시도를 포함하여 시도하는 총 횟수다. 모두 실패하면 배달 실패 목록에 남는다."),
    "workflow.handler_retry_seconds": ("메시지 재시도 간격(초)", "실패한 메시지를 다시 처리하기 전에 기다리는 시간이다."),
    "workflow.review_limit_action": ("검토 한도 도달 시 처리", "수정 요청 횟수를 모두 사용했을 때의 처리다. arbitrate는 상위 에이전트가 결정하고, accept는 남은 문제를 기록하고 승인한다."),
    "workflow.tool_repeat_limit": ("동일 도구 호출 반복 한도", "에이전트가 파일을 바꾸지 않고 같은 도구 호출을 이 횟수보다 많이 반복하면 오류를 돌려주어 멈추게 한다. 0이면 사용하지 않는다."),
    "workflow.tool_idle_limit": ("변경 없는 호출 경고 한도", "Worker(파일을 수정하는 에이전트)가 파일을 바꾸지 않고 도구를 이 횟수만큼 호출하면 경고한다. 0이면 사용하지 않는다."),
    "workflow.ownership": ("파일 소유권", "enforce는 작업마다 수정할 파일 범위를 정하고 그 밖의 수정을 막는다. off는 제한하지 않는다."),
    "workflow.failover_after_minutes": ("모델 대체 기준 대기(분)", "AI 서비스가 이 시간(분) 이상 기다리라고 응답하면 에이전트를 다른 모델로 옮긴다. 0이면 사용하지 않는다."),
    "workflow.failover_on_usage_limit": ("사용량 한도 시 모델 대체", "구독 사용량 한도에 도달한 서비스의 에이전트를 다른 모델로 옮긴다. 한도가 풀려도 되돌리지 않는다."),
    "logging": ("로깅", "문제를 조사할 때 사용하는 기록 파일을 정한다."),
    "logging.trace_dir": ("트레이스 디렉터리", "에이전트가 주고받은 내용과 도구 사용 내역을 기록할 폴더다. 비우면 기록하지 않는다."),
    "logging.file": ("로그 파일", "프로그램의 동작 기록을 저장할 파일이다. 비우면 저장하지 않는다. API 키와 토큰은 가려서 기록한다."),
    "logging.level": ("로그 파일 수준", "로그 파일에 기록할 양이다. DEBUG가 가장 자세하고 WARNING이 가장 적다."),
    "git": ("Git", "작업 결과를 저장소에 올리는 방법을 정한다."),
    "git.remote": ("원격 저장소 이름", "작업 결과를 올릴 원격 저장소의 이름이다. 대부분 origin이다."),
    "git.push": ("완료 시 push", "작업이 끝나면 결과 브랜치를 원격 저장소에 올린다."),
    "git.create_pr": ("완료 시 PR/MR 생성", "작업이 끝나면 결과를 검토하고 병합하도록 요청하는 PR(GitLab은 MR)을 만든다. GITHUB_TOKEN 또는 GITLAB_TOKEN이 필요하다."),
    "git.hosting": ("호스팅", "PR을 만들 서비스다. auto는 원격 저장소의 주소를 보고 GitHub와 GitLab 가운데 선택한다."),
    "git.gitlab_url": ("GitLab 주소", "회사나 개인 서버에 설치한 GitLab의 주소다. gitlab.com을 사용하면 비운다."),
    "git.keep_branches": ("run 브랜치 유지", "끄면 작업이 끝난 뒤 병합을 마친 중간 브랜치를 삭제한다."),
    "git.worktree_root": ("worktree 루트", "에이전트가 파일을 수정하는 작업 폴더(worktree)를 만들 위치다. 비우면 프로젝트 폴더의 .adw/worktree 아래에 만든다."),
    "tools": ("도구", "에이전트가 실행할 수 있는 명령과 실행 환경을 정한다."),
    "tools.allowed_commands": ("Worker 허용 명령", "에이전트가 실행할 수 있는 명령의 앞부분을 한 줄에 하나씩 적는다. 여기에 없는 명령은 실행하지 않는다."),
    "tools.command_timeout": ("명령 제한 시간(초)", "명령 하나가 이 시간 안에 끝나지 않으면 중단한다."),
    "tools.sandbox": ("샌드박스", "에이전트가 실행하는 명령을 이 PC와 분리할지 정한다."),
    "tools.sandbox.kind": ("실행 위치", "none은 이 PC에서 바로 실행한다. docker는 명령마다 분리된 컨테이너에서 실행하며 Docker가 설치되어 있어야 한다."),
    "tools.sandbox.image": ("컨테이너 이미지", "docker로 실행할 때 사용할 이미지다. 허용 명령의 프로그램이 이미지에 설치되어 있어야 한다."),
    "tools.sandbox.network": ("컨테이너 네트워크", "컨테이너의 네트워크 연결 방식이다. none은 인터넷을 사용할 수 없고 bridge는 사용할 수 있다."),
    "tools.sandbox.memory": ("메모리 제한", "컨테이너 하나가 사용할 수 있는 메모리다. 예: 4g"),
    "tools.sandbox.cpus": ("CPU 제한", "컨테이너 하나가 사용할 수 있는 CPU 코어 수다."),
    "tools.sandbox.pids_limit": ("프로세스 수 제한", "컨테이너 하나에서 동시에 실행할 수 있는 프로세스 수다."),
    "tools.sandbox.docker_path": ("docker 실행 파일", "docker 프로그램의 이름이나 위치다. 대부분 docker 그대로 둔다."),
    "tools.sandbox.extra_args": ("docker run 추가 인자", "컨테이너를 시작할 때 docker run에 덧붙일 옵션을 한 줄에 하나씩 적는다. 비워도 된다."),
    "rules": ("규칙", "에이전트가 지켜야 할 규칙 파일을 정한다."),
    "rules.paths": ("규칙 파일 경로", "에이전트에게 함께 전달할 규칙 파일이나 폴더를 한 줄에 하나씩 적는다. 예: AGENTS.md"),
}


def _resolve(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in node:
        node = schema["$defs"][node["$ref"].rsplit("/", 1)[-1]]
    return node


def _field(schema: dict[str, Any], path: str, node: dict[str, Any], value: Any) -> dict[str, Any]:
    node = _resolve(schema, node)
    nullable = False
    if "anyOf" in node:
        options = [_resolve(schema, o) for o in node["anyOf"]]
        typed = [o for o in options if o.get("type") != "null"]
        nullable = len(typed) < len(options)
        node = typed[0] if len(typed) == 1 else {"type": "string"}
    label, help_text = _LABELS.get(path, (path.rsplit(".", 1)[-1], ""))
    field: dict[str, Any] = {"path": path, "label": label, "help": help_text, "nullable": nullable,
                             "default": node.get("default"), "value": value}
    if "enum" in node:
        field.update(type="enum", choices=list(node["enum"]))
    elif node.get("type") == "array":
        field["type"] = "string_list"
    elif node.get("type") in ("boolean", "integer", "number", "string"):
        field["type"] = node["type"]
    else:
        field["type"] = "string"
    return field


def _provider_field(schema: dict[str, Any], sub: str, key: str, prop: dict[str, Any]) -> dict[str, Any]:
    field = _field(schema, f"{sub}.*.{key}", prop, None) | {"path": key}
    if "choices" in field:
        field["choices"] = [c for c in field["choices"] if c != KIND_FAKE]  # the test double is not a provider
    return field


_MAX_SAFE_INTEGER = 2**53 - 1  # JavaScript's Number.MAX_SAFE_INTEGER


def json_safe(value: Any) -> Any:
    """The configuration for a JavaScript client: integers beyond 2^53 (Discord snowflake ids) become
    strings, since JSON.parse would round them. Pydantic reads a numeric string back into an int field."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and abs(value) > _MAX_SAFE_INTEGER:
        return str(value)
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_safe(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)  # .inf/.nan in the file: JSON has no such numbers and the page must still open the form
    if value is None or isinstance(value, (str, int, float)):
        return value
    return str(value)  # e.g. a YAML date in a file that failed validation: shown as text, never a 500


def config_json(cfg: AdwConfig) -> dict[str, Any]:
    return json_safe(cfg.model_dump(mode="json"))


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        out[key] = _deep_merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def unvalidated_config(root: Path, fallback: AdwConfig) -> dict[str, Any]:
    """The file's own values over the defaults when it does not validate as a whole (one bad item must not
    turn the form into all defaults); the defaults alone when it is not even a YAML mapping."""
    defaults = config_json(fallback)
    try:
        raw = yaml.safe_load((root / CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return defaults
    return _deep_merge(defaults, json_safe(raw)) if isinstance(raw, dict) else defaults


_ROOT_LABEL = "일반"  # label of the fields at the top level of the file
_ROOT_HELP = "프로젝트 전체에 적용하는 설정이다."
_ROOT_GROUP = "general"  # their menu key; no configuration section has this name


def form_sections(cfg: AdwConfig, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Flat list of sections (one per model, nested models as their own section) with typed fields. The
    providers mapping is one field of type ``providers`` whose ``fields`` describe a ProviderConfig.
    ``group`` and ``group_label`` name the top-level section a section belongs to: the page's settings menu has
    one entry per group. ``data`` (default: ``cfg``'s values) supplies the field values, e.g. those of a file
    that does not validate."""
    schema = AdwConfig.model_json_schema()
    data = config_json(cfg) if data is None else data
    sections: list[dict[str, Any]] = []

    def walk(path: str, node: dict[str, Any], value: dict[str, Any], group: tuple[str, str] | None = None) -> None:
        node = _resolve(schema, node)
        label, help_text = _LABELS.get(path, (path, "")) if path else (_ROOT_LABEL, _ROOT_HELP)
        group = group or (path or _ROOT_GROUP, label)
        section = {"path": path, "label": label, "help": help_text, "group": group[0], "group_label": group[1], "fields": []}
        sections.append(section)
        nested: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for key, prop in node["properties"].items():
            sub = f"{path}.{key}" if path else key
            resolved = _resolve(schema, prop)
            if resolved.get("type") == "object" and "additionalProperties" in resolved:
                item = _resolve(schema, resolved["additionalProperties"])
                plabel, phelp = _LABELS.get(sub, (key, ""))
                raw = value.get(key)
                providers = {n: p for n, p in raw.items() if isinstance(p, dict)} if isinstance(raw, dict) else {}
                section["fields"].append({
                    "path": sub, "label": plabel, "help": phelp, "type": "providers", "value": providers,
                    "fields": [_provider_field(schema, sub, k, p) for k, p in item["properties"].items()],
                    "fixed": sorted(n for n in providers if n in default_providers()),
                    "login_kinds": sorted(CLI_LOGIN_KINDS),  # kinds that take no API key variable
                })
            elif resolved.get("type") == "object" and "properties" in resolved:
                child = value.get(key)
                nested.append((sub, resolved, child if isinstance(child, dict) else {}))
            else:
                section["fields"].append(_field(schema, sub, prop, value.get(key)))
        for sub, resolved, sub_value in nested:
            walk(sub, resolved, sub_value, group if path else None)  # a top-level section starts its own group

    walk("", schema, data)
    return [s for s in sections if s["fields"]]


def _config_to_yaml(cfg: AdwConfig) -> str:
    return yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False, allow_unicode=True)


_PROVIDERS_PATH = "models.providers"
_SECRET_VALUE_PLACE = "키나 토큰의 값은 이 칸이 아니라 왼쪽 메뉴 'API 키·토큰'에 입력하세요."
_NOT_A_MAPPING = "설정 값의 형식이 올바르지 않습니다. 화면을 새로 연 뒤 다시 저장하세요."


def _item_name(loc: str) -> str:
    """How the form names the item at ``loc`` (a dotted path, possibly of a value inside the item): its label in
    quotes, with the provider's name for a column of the provider table."""
    parts = loc.split(".")
    if loc.startswith(f"{_PROVIDERS_PATH}.") and len(parts) > 3:
        label = _LABELS.get(f"{_PROVIDERS_PATH}.*.{parts[3]}", (parts[3], ""))[0]
        return f"프로바이더 {parts[2]}의 '{label}'"
    while parts and ".".join(parts) not in _LABELS:
        parts.pop()  # the index of a list entry, or an item without a label
    return f"'{_LABELS['.'.join(parts)][0]}'" if parts else f"'{loc}'"


class ConfigInvalid(ValueError):
    """A configuration the form may not save. ``errors`` has one ``{"loc", "msg"}`` per rejected value, for the
    input at that path; the message names each item as the form labels it. Neither repeats a rejected value."""

    def __init__(self, exc: ValidationError | None = None, errors: list[dict[str, str]] | None = None):
        self.errors = errors if errors is not None else [
            {"loc": loc, "msg": msg} for loc, msg in (validation_problems(exc) if exc else [])]
        super().__init__(" ".join(f"{_item_name(e['loc'])} 항목: {e['msg']}" for e in self.errors))


def _secret_name_errors(cfg: AdwConfig) -> list[dict[str, str]]:
    """The variable names the configuration points secrets at must be names the store accepts; otherwise the
    key could never be entered from the dashboard (the row would have to be hidden and the runtime would
    fail for a missing token). Reported per field so the form marks the right input. A refused name is most
    often the key itself, typed into the name field: the message says where the value goes."""
    errors = []
    fields = [("messenger.discord.token_env", cfg.messenger.discord.token_env)]
    fields += [(f"{_PROVIDERS_PATH}.{n}.api_key_env", p.api_key_env) for n, p in cfg.models.providers.items()
               if p.api_key_env and p.kind not in CLI_LOGIN_KINDS]
    for loc, name in fields:
        try:
            SecretStore.check_name(name)
        except ValueError as exc:
            errors.append({"loc": loc, "msg": f"{exc} {_SECRET_VALUE_PLACE}"})
    return errors


def validate_config(data: dict[str, Any]) -> AdwConfig:
    if not isinstance(data, dict):
        raise ValueError(_NOT_A_MAPPING)
    try:
        cfg = AdwConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigInvalid(exc) from exc
    if errors := _secret_name_errors(cfg):
        raise ConfigInvalid(errors=errors)
    return cfg


def save_config(root: Path, data: dict[str, Any]) -> AdwConfig:
    """Validate and write ``.adw/config.yaml`` (comments of a hand-written file are not kept)."""
    cfg = validate_config(data)
    path = root / CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text("# ADW project configuration (edited from the dashboard). Secrets are environment variables only.\n"
                   + _config_to_yaml(cfg), encoding="utf-8")
    tmp.replace(path)
    return cfg

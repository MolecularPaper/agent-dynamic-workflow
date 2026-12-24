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
# the item: one short sentence in the polite form that says what it is and, where it matters, what to enter,
# with technical terms spelled out. Every item and every section has one.
_LABELS: dict[str, tuple[str, str]] = {
    "project": ("프로젝트 이름", "화면에 표시할 프로젝트 이름입니다."),
    "messenger": ("메신저", "메시지를 주고받는 방법을 정합니다."),
    "messenger.type": ("메신저 종류", "메시지를 주고받을 곳을 선택합니다.\n- file: 이 화면\n- memory: 테스트용"),
    "messenger.discord": ("Discord", "메신저 종류가 Discord일 때 사용합니다."),
    "messenger.discord.guild_id": ("서버(길드) id", "ADW가 사용할 Discord 서버의 고유 번호입니다.\n개발자 모드에서 서버 이름을 우클릭하여 복사해주세요."),
    "messenger.discord.token_env": ("봇 토큰 환경 변수 이름", "봇 토큰을 보관하는 항목의 이름입니다.\n토큰은 'API 키·토큰'에 입력해주세요."),
    "messenger.discord.category": ("카테고리", "채널을 묶을 Discord 카테고리 이름입니다.\n비우면 프로젝트의 이름이 사용됩니다."),
    "messenger.discord.control_channel": ("명령 채널", "/adw 명령을 입력하는 채널의 이름입니다."),
    "messenger.discord.org_channel": ("조직 채널", "조직 변경을 논의하는 채널의 이름입니다."),
    "messenger.discord.runs_forum": ("run 포럼", "작업마다 게시글이 생성되는 포럼 채널의 이름입니다."),
    "messenger.discord.dept_channel_prefix": ("부서 채널 접두어", "부서별 채널 이름의 앞부분입니다."),
    "messenger.discord.avatar_base_url": ("아바타 기본 URL", "에이전트 프로필 이미지가 위치한 기본 주소입니다."),
    "messenger.file": ("메시지 이력 파일", "메신저 종류가 file일 때 사용합니다."),
    "messenger.file.dir": ("이력 디렉터리", "메시지 이력 파일을 저장할 폴더입니다.\n비우면 사용자 폴더의 .adw/ledger가 사용됩니다."),
    "messenger.file.fsync": ("레코드마다 fsync", "메시지를 기록할 때마다 디스크에 즉시 저장합니다.\n끄면 정전 시 마지막 메시지가 사라질 수 있습니다."),
    "messenger.file.mirror": ("이력 미러", "메시지 이력의 사본을 보관하는 설정입니다."),
    "messenger.file.mirror.enabled": ("미러 사용", "메시지 이력의 사본을 원격 저장소에 올립니다."),
    "messenger.file.mirror.branch": ("미러 브랜치", "사본을 올릴 브랜치의 이름입니다.\n이름은 adw/로 시작해야 합니다."),
    "messenger.file.mirror.interval_seconds": ("동기화 간격(초)", "사본을 올리는 간격입니다.\n10초 이상으로 입력해주세요."),
    "messenger.file.mirror.push_branches": ("adw/* 브랜치도 push", "에이전트가 작업한 브랜치도 함께 올립니다."),
    "models": ("모델", "에이전트가 사용할 AI 모델을 정합니다."),
    "models.management_model": ("Management 모델", "관리 역할 에이전트가 사용할 Claude 모델입니다.\n예: claude-opus-5-5"),
    "models.management_effort": ("Management effort", "관리 역할 에이전트가 검토하는 깊이입니다.\n높을수록 시간과 비용이 증가합니다."),
    "models.strategy": ("하위 계층 선택 전략", "부서와 팀 에이전트의 모델을 선택하는 기준입니다.\n- cost_efficient: 비용 효율\n- quality_first: 품질 우선\n- balanced: 균형"),
    "models.catalog_path": ("추가 카탈로그 경로", "모델을 추가로 등록하는 파일의 위치입니다.\n비우면 프로젝트의 .adw/models.yaml이 사용됩니다."),
    "models.providers": ("프로바이더", "AI 모델을 제공하는 서비스의 목록입니다."),
    "models.providers.*.kind": ("종류", "서비스에 접속하는 방식입니다.\n- claude_code: API 키 대신 Claude Code 로그인\n- codex: API 키 대신 Codex 로그인\n- antigravity: API 키 대신 Antigravity 로그인"),
    "models.providers.*.api_key_env": ("API 키 환경 변수", "API 키를 보관하는 항목의 이름입니다.\n키는 'API 키·토큰'에 입력해주세요."),
    "models.providers.*.base_url": ("기본 URL", "서비스의 접속 주소입니다.\n예: https://api.deepseek.com"),
    "models.providers.*.cli_path": ("CLI 경로", "claude 또는 codex 또는 agy 프로그램의 위치입니다.\n비우면 자동으로 찾습니다."),
    "models.providers.*.max_tokens_param": ("max tokens 파라미터", "응답 길이 제한을 전달할 때 사용하는 파라미터 이름입니다.\n- OpenAI: max_completion_tokens\n- 기타: max_tokens"),
    "models.providers.*.enabled": ("사용 여부", "이 서비스를 사용할지 정합니다."),
    "workflow": ("워크플로우", "작업을 진행하는 방식과 한도를 정합니다."),
    "workflow.max_feedback_rounds": ("최대 FEEDBACK 라운드", "수정 요청을 허용할 횟수입니다.\n0을 입력하면 제한하지 않습니다."),
    "workflow.max_rejects": ("최대 REJECT 횟수", "반려를 허용할 횟수입니다.\n0을 입력하면 제한하지 않습니다."),
    "workflow.max_agent_turns": ("에이전트 턴당 도구 루프 상한", "에이전트가 메시지 하나를 처리하는 최대 반복 횟수입니다."),
    "workflow.budget_usd": ("run 예산(USD)", "작업 한 건에 사용할 수 있는 금액입니다."),
    "workflow.max_parallel_llm": ("동시 LLM 호출 수", "AI 서비스 하나에 동시에 보내는 요청 수입니다."),
    "workflow.auto_resume": ("시작 시 자동 재개", "런타임을 시작할 때 끝나지 않은 작업을 이어서 진행합니다.\nDiscord에서는 동작하지 않습니다."),
    "workflow.retry_backoff_minutes": ("프로바이더 재시도 대기(분)", "AI 서비스가 실패했을 때 기다릴 시간을 순서대로 입력합니다.\n비우면 다시 시도하지 않습니다."),
    "workflow.max_handler_attempts": ("메시지 처리 시도 횟수", "메시지 처리를 시도하는 총 횟수입니다."),
    "workflow.handler_retry_seconds": ("메시지 재시도 간격(초)", "실패한 메시지를 다시 처리하기 전에 기다리는 시간입니다."),
    "workflow.review_limit_action": ("검토 한도 도달 시 처리", "수정 요청 횟수를 모두 사용했을 때의 처리입니다.\n- arbitrate: 상위 에이전트가 결정\n- accept: 승인"),
    "workflow.tool_repeat_limit": ("동일 도구 호출 반복 한도", "같은 도구 호출을 이 횟수보다 많이 반복하면 멈춥니다.\n0을 입력하면 사용하지 않습니다."),
    "workflow.tool_idle_limit": ("변경 없는 호출 경고 한도", "파일 변경 없이 도구를 이 횟수만큼 호출하면 경고합니다.\n0을 입력하면 사용하지 않습니다."),
    "workflow.ownership": ("파일 소유권", "작업마다 수정할 수 있는 파일 범위를 제한합니다.\n- off: 제한 없음"),
    "workflow.failover_after_minutes": ("모델 대체 기준 대기(분)", "AI 서비스가 이 시간 이상 대기를 요구하면 다른 모델로 전환합니다.\n0을 입력하면 사용하지 않습니다."),
    "workflow.failover_on_usage_limit": ("사용량 한도 시 모델 대체", "사용량 한도에 도달하면 다른 모델로 전환합니다.\n한도가 해제되어도 이전 모델로 돌아가지 않습니다."),
    "logging": ("로깅", "문제를 조사할 때 사용하는 기록 파일을 정합니다."),
    "logging.trace_dir": ("트레이스 디렉터리", "에이전트의 대화와 도구 사용 내역을 기록할 폴더입니다.\n비우면 기록하지 않습니다."),
    "logging.file": ("로그 파일", "프로그램의 동작 기록을 저장할 파일입니다.\n비우면 저장하지 않습니다."),
    "logging.level": ("로그 파일 수준", "로그 파일에 기록할 상세 수준입니다.\nDEBUG가 가장 자세합니다."),
    "git": ("Git", "작업 결과를 저장소에 올리는 방법을 정합니다."),
    "git.remote": ("원격 저장소 이름", "작업 결과를 올릴 원격 저장소의 이름입니다.\n기본값은 origin입니다."),
    "git.push": ("완료 시 push", "작업이 끝나면 결과 브랜치를 원격 저장소에 올립니다."),
    "git.create_pr": ("완료 시 PR/MR 생성", "작업이 끝나면 병합 요청을 만듭니다.\nGITHUB_TOKEN 또는 GITLAB_TOKEN이 필요합니다."),
    "git.hosting": ("호스팅", "PR을 생성할 호스팅 서비스입니다.\n- auto: 원격 저장소 주소로 자동 판단"),
    "git.gitlab_url": ("GitLab 주소", "직접 설치한 GitLab의 주소입니다.\ngitlab.com을 사용하면 비워주세요."),
    "git.keep_branches": ("run 브랜치 유지", "작업이 끝난 뒤에도 중간 브랜치를 남겨 둡니다."),
    "git.worktree_root": ("worktree 루트", "에이전트의 작업 폴더를 만들 위치입니다.\n비우면 프로젝트의 .adw/worktree가 사용됩니다."),
    "tools": ("도구", "에이전트가 실행할 수 있는 명령을 정합니다."),
    "tools.allowed_commands": ("Worker 허용 명령", "에이전트가 실행할 수 있는 명령의 앞부분입니다.\n한 줄에 하나씩 입력해주세요."),
    "tools.command_timeout": ("명령 제한 시간(초)", "명령 하나가 이 시간 안에 끝나지 않으면 중단합니다."),
    "tools.sandbox": ("샌드박스", "에이전트가 실행하는 명령을 이 PC와 분리할지 정합니다."),
    "tools.sandbox.kind": ("실행 위치", "명령을 실행할 위치입니다.\n- none: 이 PC\n- docker: 컨테이너"),
    "tools.sandbox.image": ("컨테이너 이미지", "docker로 실행할 때 사용할 이미지입니다."),
    "tools.sandbox.network": ("컨테이너 네트워크", "컨테이너의 인터넷 사용 여부를 설정합니다.\n- none: 차단\n- bridge: 허용"),
    "tools.sandbox.memory": ("메모리 제한", "컨테이너 하나가 사용할 수 있는 메모리입니다.\n예: 4g"),
    "tools.sandbox.cpus": ("CPU 제한", "컨테이너 하나가 사용할 수 있는 CPU 코어 수입니다."),
    "tools.sandbox.pids_limit": ("프로세스 수 제한", "컨테이너 하나에서 실행할 수 있는 프로세스 수입니다."),
    "tools.sandbox.docker_path": ("docker 실행 파일", "Docker 프로그램의 이름이나 경로입니다.\n기본값은 docker입니다."),
    "tools.sandbox.extra_args": ("docker run 추가 인자", "docker run에 추가할 옵션입니다.\n한 줄에 하나씩 입력해주세요."),
    "rules": ("규칙", "에이전트가 지켜야 할 규칙 파일입니다."),
    "rules.paths": ("규칙 파일 경로", "에이전트에게 전달할 규칙 파일이나 폴더입니다.\n한 줄에 하나씩 입력해주세요."),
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
_ROOT_HELP = "프로젝트 전체에 적용되는 설정입니다."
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

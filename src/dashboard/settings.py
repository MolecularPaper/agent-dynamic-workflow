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
from src.llm.base import KIND_CLAUDE_CODE, KIND_FAKE
from src.secrets import SecretStore

# Korean labels and help texts by dotted path (the schema carries the English field names only). The page shows
# a help text as the hover tooltip of its label: it says what the label and the input do not already say (a
# select shows its choices, a list input its one-per-line placeholder).
_LABELS: dict[str, tuple[str, str]] = {
    "project": ("프로젝트 이름", "브랜치·worktree 이름과 화면에 표시되는 이름"),
    "messenger": ("메신저", ""),
    "messenger.type": ("메신저 종류", "discord: 운영용. file: 메시지를 run마다 JSONL 파일에 기록. memory: 테스트 전용"),
    "messenger.discord": ("Discord", ""),
    "messenger.discord.guild_id": ("서버(길드) id", "Discord 서버 설정 > 위젯, 또는 개발자 모드에서 서버 우클릭 > ID 복사"),
    "messenger.discord.token_env": ("봇 토큰 환경 변수 이름", "값은 'API 키·토큰'에서 저장한다"),
    "messenger.discord.control_channel": ("명령 채널", "slash command를 받는 텍스트 채널 이름"),
    "messenger.discord.org_channel": ("조직 채널", "HR과 Director의 조직 변경 스레드"),
    "messenger.discord.runs_forum": ("run 포럼", "run마다 게시글 1개"),
    "messenger.discord.dept_channel_prefix": ("부서 채널 접두어", "부서마다 채널 하나, 작업지시마다 스레드 하나"),
    "messenger.discord.avatar_base_url": ("아바타 기본 URL", "<url>/<role>.png 형태의 에이전트 아바타(선택)"),
    "messenger.file": ("메시지 이력 파일", "messenger.type이 file일 때: run마다 JSONL 이력 파일 하나, 재시작 후 이력 복원"),
    "messenger.file.dir": ("이력 디렉터리", "비우면 $ADW_HOME/ledger/<프로젝트>. 상대 경로는 프로젝트 기준"),
    "messenger.file.fsync": ("레코드마다 fsync", "끄면 빠르지만 정전 시 마지막 레코드를 잃을 수 있다"),
    "messenger.file.mirror": ("이력 미러", "이력 디렉터리를 원격 저장소의 브랜치에 커밋·push하고 adw/* 브랜치도 함께 push"),
    "messenger.file.mirror.enabled": ("미러 사용", "컨테이너처럼 디스크가 사라질 수 있는 환경에서 켠다"),
    "messenger.file.mirror.branch": ("미러 브랜치", "adw/<이름>; run id 모양의 이름은 불가"),
    "messenger.file.mirror.interval_seconds": ("동기화 간격(초)", "최소 10"),
    "messenger.file.mirror.push_branches": ("adw/* 브랜치도 push", "끄면 이력 브랜치만 push한다"),
    "models": ("모델", ""),
    "models.management_model": ("Management 모델", "Director·Division·HR가 쓰는 Claude 모델 id"),
    "models.management_effort": ("Management effort", ""),
    "models.strategy": ("하위 계층 선택 전략", ""),
    "models.catalog_path": ("추가 카탈로그 경로", "모델 화면의 동기화 결과와 운영자 점수(프로젝트 상대 경로)"),
    "models.providers": ("프로바이더", "kind가 claude_code이면 API 키 대신 claude CLI 로그인을 쓴다. 기본 프로바이더(anthropic, openai, gemini)는 항상 존재하며 키가 없으면 쓰이지 않는다"),
    "models.providers.*.kind": ("종류", ""),
    "models.providers.*.api_key_env": ("API 키 환경 변수", "값은 'API 키·토큰'에서 저장한다. 인증 없는 로컬 서버는 비운다"),
    "models.providers.*.base_url": ("기본 URL", "openai_compat 서버 주소(예: https://api.deepseek.com)"),
    "models.providers.*.cli_path": ("claude CLI 경로", "claude_code에서 PATH에 없을 때만"),
    "models.providers.*.max_tokens_param": ("max tokens 파라미터", "OpenAI 추론 모델은 max_completion_tokens, 대부분의 호환 서버는 max_tokens"),
    "workflow": ("워크플로우", ""),
    "workflow.max_feedback_rounds": ("최대 FEEDBACK 라운드", "0이면 제한하지 않는다"),
    "workflow.max_rejects": ("최대 REJECT 횟수", "0이면 제한하지 않는다"),
    "workflow.max_agent_turns": ("에이전트 턴당 도구 루프 상한", ""),
    "workflow.budget_usd": ("run 예산(USD)", "초과 시 Director가 사용자 승인을 요청한다"),
    "workflow.max_parallel_llm": ("동시 LLM 호출 수", ""),
    "workflow.auto_resume": ("시작 시 자동 재개", "런타임이 시작되면 끝나지 않은 run의 미처리 메시지를 다시 투입한다"),
    "workflow.retry_backoff_minutes": ("프로바이더 재시도 대기(분)", "재시도 소진 후 n번째 대기 시간. 마지막 값이 반복된다. 비우면 /adw resume까지 대기"),
    "workflow.max_handler_attempts": ("메시지 처리 시도 횟수", "프로바이더 외 사유(턴 한도, 도구 오류 등)로 실패한 메시지를 다시 시도하는 총 횟수. 소진하면 배달 실패 목록에 남는다"),
    "workflow.handler_retry_seconds": ("메시지 재시도 간격(초)", ""),
    "workflow.review_limit_action": ("검토 한도 도달 시 처리", "arbitrate: 상위자가 수락·수정 지시·재작업 중 하나로 결정. accept: 미해결 사항을 남기고 수락(이전 방식)"),
    "workflow.tool_repeat_limit": ("동일 도구 호출 반복 한도", "파일 변경 없이 같은 호출을 이 횟수보다 많이 반복하면 오류로 응답한다. 0이면 사용 안 함"),
    "workflow.tool_idle_limit": ("변경 없는 호출 경고 한도", "Worker가 파일 변경 없이 이 횟수만큼 호출하면 결과에 경고를 덧붙인다. 0이면 사용 안 함"),
    "workflow.ownership": ("파일 소유권", "enforce: 한 계획 안의 작업들이 바꿀 경로를 선언하고, 겹치면 선후 관계를 두며, Worker는 자기 작업 경로 밖의 변경을 제출할 수 없다. off: 제한 없음"),
    "workflow.failover_after_minutes": ("모델 대체 기준 대기(분)", "프로바이더가 이 시간 이상 대기를 요구하면 해당 모델을 배정에서 제외하고 에이전트를 다른 모델로 옮긴다. 0이면 사용 안 함"),
    "workflow.failover_on_usage_limit": ("사용량 한도 시 모델 대체", "구독 사용량 한도로 정지된 프로바이더의 부서·팀 에이전트를 다른 모델로 옮긴다. 한도가 풀려도 되돌리지 않는다"),
    "logging": ("로깅", ""),
    "logging.trace_dir": ("트레이스 디렉터리", "에이전트 턴·도구 호출을 run별 JSONL로 기록(비우면 끔). 상대 경로는 프로젝트 기준"),
    "logging.file": ("로그 파일", "src.* 로그를 이 파일에도 기록(비우면 끔). 비밀값은 가려진다"),
    "logging.level": ("로그 파일 수준", ""),
    "git": ("Git", ""),
    "git.remote": ("원격 저장소 이름", ""),
    "git.push": ("완료 시 push", ""),
    "git.create_pr": ("완료 시 PR/MR 생성", "GITHUB_TOKEN 또는 GITLAB_TOKEN이 필요하다"),
    "git.hosting": ("호스팅", ""),
    "git.gitlab_url": ("GitLab 주소", "자체 호스팅 GitLab(선택)"),
    "git.keep_branches": ("run 브랜치 유지", ""),
    "git.worktree_root": ("worktree 루트", "비우면 ~/.adw/worktrees/<project>"),
    "tools": ("도구", ""),
    "tools.allowed_commands": ("Worker 허용 명령", "허용되는 명령 접두어"),
    "tools.command_timeout": ("명령 제한 시간(초)", ""),
    "tools.sandbox": ("샌드박스", ""),
    "tools.sandbox.kind": ("실행 위치", "none: 이 사용자 권한으로 호스트에서 실행(파일 샌드박스 밖과 프로세스 환경에 접근 가능), docker: 명령마다 새 컨테이너"),
    "tools.sandbox.image": ("컨테이너 이미지", "allowed_commands와 checks.commands의 도구를 포함해야 한다"),
    "tools.sandbox.network": ("컨테이너 네트워크", "docker --network 값"),
    "tools.sandbox.memory": ("메모리 제한", ""),
    "tools.sandbox.cpus": ("CPU 제한", ""),
    "tools.sandbox.pids_limit": ("프로세스 수 제한", ""),
    "tools.sandbox.docker_path": ("docker 실행 파일", ""),
    "tools.sandbox.extra_args": ("docker run 추가 인자", ""),
    "checks": ("최종 검증", ""),
    "checks.commands": ("검증 명령", "최종 보고 전에 run 브랜치에서 실행"),
    "checks.gate": ("검증 실패 시 수정 지시", "검증 명령이 실패하면 최종 보고 대신 수정 작업 지시서를 발행한다"),
    "checks.max_fix_rounds": ("검증 수정 최대 횟수", "이 횟수 뒤에도 실패하면 checks_passed=false로 최종 보고한다"),
    "rules": ("규칙", ""),
    "rules.paths": ("규칙 파일 경로", "모든 에이전트 프롬프트에 주입"),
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
        label, help_text = _LABELS.get(path, (path, "")) if path else (_ROOT_LABEL, "")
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


class ConfigInvalid(ValueError):
    def __init__(self, exc: ValidationError | None = None, errors: list[dict[str, str]] | None = None):
        self.errors = errors if errors is not None else [
            {"loc": ".".join(str(p) for p in e["loc"]), "msg": e["msg"]} for e in (exc.errors() if exc else [])]
        super().__init__("; ".join(f"{e['loc']}: {e['msg']}" for e in self.errors) or str(exc))


def _secret_name_errors(cfg: AdwConfig) -> list[dict[str, str]]:
    """The variable names the configuration points secrets at must be names the store accepts; otherwise the
    key could never be entered from the dashboard (the row would have to be hidden and the runtime would
    fail for a missing token). Reported per field so the form marks the right input."""
    errors = []
    fields = [("messenger.discord.token_env", cfg.messenger.discord.token_env)]
    fields += [(f"models.providers.{n}.api_key_env", p.api_key_env) for n, p in cfg.models.providers.items()
               if p.api_key_env and p.kind != KIND_CLAUDE_CODE]
    for loc, name in fields:
        try:
            SecretStore.check_name(name)
        except ValueError as exc:
            errors.append({"loc": loc, "msg": str(exc)})
    return errors


def validate_config(data: dict[str, Any]) -> AdwConfig:
    if not isinstance(data, dict):
        raise ValueError("config must be a mapping")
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

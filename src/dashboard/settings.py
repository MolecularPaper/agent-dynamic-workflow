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
from src.i18n import t
from src.llm.base import CLI_LOGIN_KINDS, KIND_FAKE
from src.secrets import SecretStore

# The label and help text of the item at a dotted path are ``settings.fields.<path>`` of the catalogs (the schema
# carries the English field names only). The page shows a help text as the hover tooltip of its label. A help
# text is written for an operator who knows nothing about the item: it says what the item is and, where it
# matters, what to enter, with technical terms spelled out. Every item and every section has one.
_FIELD_KEY = "settings.fields.{path}.{text}"


def _label(path: str) -> str | None:
    """The label of the item at ``path``; None for an item the catalogs do not describe."""
    try:
        return t(_FIELD_KEY.format(path=path, text="label"))
    except KeyError:
        return None


def _texts(path: str, fallback: str) -> tuple[str, str]:
    """The label and the help text of the item at ``path``; ``fallback`` and no help text for an item the
    catalogs do not describe."""
    label = _label(path)
    return (fallback, "") if label is None else (label, t(_FIELD_KEY.format(path=path, text="help")))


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
    label, help_text = _texts(path, path.rsplit(".", 1)[-1])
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


_ROOT_LABEL = "settings.root.label"  # key of the label of the fields at the top level of the file
_ROOT_HELP = "settings.root.help"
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
        label, help_text = _texts(path, path) if path else (t(_ROOT_LABEL), t(_ROOT_HELP))
        group = group or (path or _ROOT_GROUP, label)
        section = {"path": path, "label": label, "help": help_text, "group": group[0], "group_label": group[1], "fields": []}
        sections.append(section)
        nested: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for key, prop in node["properties"].items():
            sub = f"{path}.{key}" if path else key
            resolved = _resolve(schema, prop)
            if resolved.get("type") == "object" and "additionalProperties" in resolved:
                item = _resolve(schema, resolved["additionalProperties"])
                plabel, phelp = _texts(sub, key)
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


def _item_name(loc: str) -> str:
    """How the form names the item at ``loc`` (a dotted path, possibly of a value inside the item): its label in
    quotes, with the provider's name for a column of the provider table."""
    parts = loc.split(".")
    if loc.startswith(f"{_PROVIDERS_PATH}.") and len(parts) > 3:
        label = _label(f"{_PROVIDERS_PATH}.*.{parts[3]}") or parts[3]
        return t("errors.config.provider_item", provider=parts[2], label=label)
    while parts and _label(".".join(parts)) is None:
        parts.pop()  # the index of a list entry, or an item without a label
    return f"'{_label('.'.join(parts))}'" if parts else f"'{loc}'"


class ConfigInvalid(ValueError):
    """A configuration the form may not save. ``errors`` has one ``{"loc", "msg"}`` per rejected value, for the
    input at that path; the message names each item as the form labels it. Neither repeats a rejected value."""

    def __init__(self, exc: ValidationError | None = None, errors: list[dict[str, str]] | None = None):
        self.errors = errors if errors is not None else [
            {"loc": loc, "msg": msg} for loc, msg in (validation_problems(exc) if exc else [])]
        super().__init__(" ".join(t("errors.config.item_problem", item=_item_name(e["loc"]), problem=e["msg"])
                                  for e in self.errors))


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
            errors.append({"loc": loc, "msg": t("errors.config.secret_name", problem=exc)})
    return errors


def validate_config(data: dict[str, Any]) -> AdwConfig:
    if not isinstance(data, dict):
        raise ValueError(t("errors.config.form_not_a_mapping"))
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

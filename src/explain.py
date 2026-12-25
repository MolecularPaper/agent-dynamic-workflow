"""Wording, for the operator, of failures that libraries report in English: a value that a pydantic model rejects
and a file that cannot be read or parsed.

The wording says what is wrong and what to enter instead. It never repeats the rejected value or a line of the
file: either may be a secret (a token typed into the wrong field, a line of ``secrets.yaml``)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import yaml
from pydantic import ValidationError

from src.i18n import t

_QUOTED = re.compile(r"'([^']*)'")  # a choice in pydantic's "'a', 'b' or 'c'"
_INTEGER = "errors.validation.integer"
_NUMBER = "errors.validation.number"
_BOOLEAN = "errors.validation.boolean"
_MAPPING = "errors.validation.mapping"

# pydantic error type -> key of the wording; ``{{name}}`` is filled from the error's context
_VALIDATION = {
    "missing": "errors.validation.missing",
    "int_parsing": _INTEGER,
    "int_type": _INTEGER,
    "int_from_float": _INTEGER,
    "float_parsing": _NUMBER,
    "float_type": _NUMBER,
    "finite_number": "errors.validation.finite_number",
    "bool_parsing": _BOOLEAN,
    "bool_type": _BOOLEAN,
    "string_type": "errors.validation.string",
    "list_type": "errors.validation.list",
    "dict_type": _MAPPING,
    "model_type": _MAPPING,
    "greater_than": "errors.validation.greater_than",
    "greater_than_equal": "errors.validation.greater_than_equal",
    "less_than": "errors.validation.less_than",
    "less_than_equal": "errors.validation.less_than_equal",
    "string_too_short": "errors.validation.string_too_short",
    "string_too_long": "errors.validation.string_too_long",
}
_CHOICES = "errors.validation.choices"
_UNKNOWN = "errors.validation.unknown"


def explain_validation(error: Mapping[str, Any]) -> str:
    """One entry of ``ValidationError.errors()`` as a sentence. A validator's own ``ValueError`` is passed on as
    it is (the validators of this package raise sentences of the current language); an error type without a wording keeps
    pydantic's English text, which describes the expected type and does not contain the input."""
    kind, ctx = error.get("type"), error.get("ctx") or {}
    if kind == "value_error" and "error" in ctx:
        return str(ctx["error"])
    if kind == "literal_error":
        return t(_CHOICES, choices=", ".join(_QUOTED.findall(str(ctx.get("expected", "")))))
    wording = _VALIDATION.get(str(kind))
    bounds = {name: f"{value:g}" if isinstance(value, float) else value for name, value in ctx.items()}  # 0, not 0.0
    try:
        return t(wording, **bounds) if wording else t(_UNKNOWN, detail=error.get("msg", kind))
    except KeyError:  # a context without the bound the wording names
        return t(_UNKNOWN, detail=error.get("msg", kind))


def validation_problems(exc: ValidationError) -> list[tuple[str, str]]:
    """``(dotted location, sentence)`` for every value ``exc`` rejects."""
    return [(".".join(str(part) for part in e["loc"]), explain_validation(e)) for e in exc.errors()]


def explain_read_failure(exc: Exception) -> str:
    """Why a file or directory could not be read or parsed, as a sentence without any of its content."""
    if isinstance(exc, FileNotFoundError):
        return t("errors.read.missing")
    if isinstance(exc, PermissionError):
        return t("errors.read.permission")
    if isinstance(exc, IsADirectoryError):
        return t("errors.read.is_directory")
    if isinstance(exc, NotADirectoryError):
        return t("errors.read.not_directory")
    if isinstance(exc, UnicodeDecodeError):
        return t("errors.read.encoding")
    if isinstance(exc, yaml.YAMLError):
        mark = getattr(exc, "problem_mark", None)
        if mark is None:
            return t("errors.read.yaml")
        return t("errors.read.yaml_at", line=mark.line + 1, column=mark.column + 1)
    if isinstance(exc, ValidationError):
        return " ".join(f"{loc}: {sentence}" for loc, sentence in validation_problems(exc))
    if isinstance(exc, OSError):
        return t("errors.read.os", detail=exc.strerror or type(exc).__name__)
    return t("errors.read.format", detail=type(exc).__name__)

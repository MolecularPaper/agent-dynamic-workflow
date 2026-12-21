"""Korean wording, for the operator, of failures that libraries report in English: a value that a pydantic model
rejects and a file that cannot be read or parsed.

The wording says what is wrong and what to enter instead. It never repeats the rejected value or a line of the
file: either may be a secret (a token typed into the wrong field, a line of ``secrets.yaml``)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import yaml
from pydantic import ValidationError

_QUOTED = re.compile(r"'([^']*)'")  # a choice in pydantic's "'a', 'b' or 'c'"
_INTEGER = "정수를 입력하세요."
_NUMBER = "숫자를 입력하세요."
_BOOLEAN = "true 또는 false를 입력하세요."
_MAPPING = "이름과 값을 짝지은 형식으로 입력하세요."

# pydantic error type -> wording; ``{name}`` is filled from the error's context
_VALIDATION = {
    "missing": "값이 없습니다. 값을 입력하세요.",
    "int_parsing": _INTEGER,
    "int_type": _INTEGER,
    "int_from_float": _INTEGER,
    "float_parsing": _NUMBER,
    "float_type": _NUMBER,
    "finite_number": "유한한 숫자를 입력하세요. inf와 nan은 사용할 수 없습니다.",
    "bool_parsing": _BOOLEAN,
    "bool_type": _BOOLEAN,
    "string_type": "글자로 된 값을 입력하세요.",
    "list_type": "여러 값을 목록으로 입력하세요.",
    "dict_type": _MAPPING,
    "model_type": _MAPPING,
    "greater_than": "{gt}보다 큰 값을 입력하세요.",
    "greater_than_equal": "{ge} 이상의 값을 입력하세요.",
    "less_than": "{lt}보다 작은 값을 입력하세요.",
    "less_than_equal": "{le} 이하의 값을 입력하세요.",
    "string_too_short": "{min_length}자 이상 입력하세요.",
    "string_too_long": "{max_length}자 이하로 입력하세요.",
}
_CHOICES = "다음 값 가운데 하나를 입력하세요: {choices}."
_UNKNOWN = "값이 올바르지 않습니다({detail})."


def explain_validation(error: Mapping[str, Any]) -> str:
    """One entry of ``ValidationError.errors()`` as a sentence. A validator's own ``ValueError`` is passed on as
    it is (the validators of this package raise Korean sentences); an error type without a wording keeps
    pydantic's English text, which describes the expected type and does not contain the input."""
    kind, ctx = error.get("type"), error.get("ctx") or {}
    if kind == "value_error" and "error" in ctx:
        return str(ctx["error"])
    if kind == "literal_error":
        return _CHOICES.format(choices=", ".join(_QUOTED.findall(str(ctx.get("expected", "")))))
    wording = _VALIDATION.get(str(kind))
    bounds = {name: f"{value:g}" if isinstance(value, float) else value for name, value in ctx.items()}  # 0, not 0.0
    try:
        return wording.format(**bounds) if wording else _UNKNOWN.format(detail=error.get("msg", kind))
    except KeyError:  # a context without the bound the wording names
        return _UNKNOWN.format(detail=error.get("msg", kind))


def validation_problems(exc: ValidationError) -> list[tuple[str, str]]:
    """``(dotted location, sentence)`` for every value ``exc`` rejects."""
    return [(".".join(str(part) for part in e["loc"]), explain_validation(e)) for e in exc.errors()]


def explain_read_failure(exc: Exception) -> str:
    """Why a file or directory could not be read or parsed, as a sentence without any of its content."""
    if isinstance(exc, FileNotFoundError):
        return "파일이나 폴더가 없습니다."
    if isinstance(exc, PermissionError):
        return "읽거나 쓸 권한이 없습니다."
    if isinstance(exc, IsADirectoryError):
        return "파일이 아니라 폴더입니다."
    if isinstance(exc, NotADirectoryError):
        return "폴더가 아닙니다."
    if isinstance(exc, UnicodeDecodeError):
        return "UTF-8 형식이 아닌 글자가 있습니다. 파일을 UTF-8 형식으로 다시 저장하세요."
    if isinstance(exc, yaml.YAMLError):
        mark = getattr(exc, "problem_mark", None)
        where = f"{mark.line + 1}번째 줄 {mark.column + 1}번째 글자 부근의 " if mark is not None else ""
        return f"{where}YAML 문법이 올바르지 않습니다."
    if isinstance(exc, ValidationError):
        return " ".join(f"{loc}: {sentence}" for loc, sentence in validation_problems(exc))
    if isinstance(exc, OSError):
        return f"운영체제가 요청을 거부했습니다({exc.strerror or type(exc).__name__})."
    return f"형식이 올바르지 않습니다({type(exc).__name__})."

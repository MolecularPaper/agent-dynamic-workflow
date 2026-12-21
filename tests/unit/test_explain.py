"""Korean wording of the failures that libraries report in English (``src.explain``): the sentences say what to
enter and never repeat the rejected value or a line of the file."""

from __future__ import annotations

import re

import pytest
import yaml
from pydantic import ValidationError

from src.config import AdwConfig
from src.explain import explain_read_failure, explain_validation, validation_problems

_SECRET = "sk-fake-0123456789abcdef"  # stands in for a key typed or saved where it does not belong


def _rejected(data: dict) -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        AdwConfig.model_validate(data)
    return caught.value


def test_rejected_values_are_explained_without_repeating_them():
    problems = dict(validation_problems(_rejected({
        "workflow": {"budget_usd": _SECRET, "max_parallel_llm": 0, "ownership": _SECRET, "retry_backoff_minutes": [1, -2]},
        "tools": {"sandbox": {"cpus": 0}}, "git": 3,
        "messenger": {"discord": {"guild_id": "1.5"}, "file": {"mirror": {"branch": "main"}}}})))
    assert problems["workflow.budget_usd"] == "숫자를 입력하세요."
    assert problems["workflow.max_parallel_llm"] == "1 이상의 값을 입력하세요."
    assert problems["workflow.ownership"] == "다음 값 가운데 하나를 입력하세요: off, enforce."
    assert problems["workflow.retry_backoff_minutes"] == "0보다 큰 숫자만 입력하세요."  # a validator of this package
    assert problems["tools.sandbox.cpus"] == "0보다 큰 값을 입력하세요."  # the bound as the operator writes it, not 0.0
    assert problems["git"] == "이름과 값을 짝지은 형식으로 입력하세요."
    assert problems["messenger.discord.guild_id"] == "정수를 입력하세요."
    assert problems["messenger.file.mirror.branch"].startswith("adw/이름 형식으로 입력하세요")
    assert not any(_SECRET in sentence for sentence in problems.values())


def test_an_error_type_without_a_wording_keeps_the_description_of_what_is_expected():
    unknown = {"type": "url_parsing", "msg": "Input should be a valid URL", "ctx": {"error": "relative URL"}}
    assert explain_validation(unknown) == "값이 올바르지 않습니다(Input should be a valid URL)."
    # a wording whose bound the error does not carry falls back the same way
    assert explain_validation({"type": "greater_than", "msg": "Input should be greater than 0"}) == \
        "값이 올바르지 않습니다(Input should be greater than 0)."


def test_a_file_that_cannot_be_parsed_is_explained_without_its_content():
    with pytest.raises(yaml.YAMLError) as caught:
        yaml.safe_load(f"OPENAI_API_KEY: [{_SECRET}\n")
    assert _SECRET in str(caught.value)  # PyYAML quotes the line, which is why its message is not shown
    sentence = explain_read_failure(caught.value)
    assert re.fullmatch(r"\d+번째 줄 \d+번째 글자 부근의 YAML 문법이 올바르지 않습니다\.", sentence)
    assert explain_read_failure(yaml.YAMLError("no position")) == "YAML 문법이 올바르지 않습니다."
    invalid = explain_read_failure(_rejected({"workflow": {"budget_usd": _SECRET}}))
    assert invalid == "workflow.budget_usd: 숫자를 입력하세요."


def test_a_file_that_cannot_be_read_is_explained_by_the_kind_of_failure():
    assert explain_read_failure(FileNotFoundError(2, "No such file or directory")) == "파일이나 폴더가 없습니다."
    assert explain_read_failure(PermissionError(13, "Permission denied")) == "읽거나 쓸 권한이 없습니다."
    assert explain_read_failure(IsADirectoryError(21, "Is a directory")) == "파일이 아니라 폴더입니다."
    assert explain_read_failure(OSError(5, "Input/output error")) == "운영체제가 요청을 거부했습니다(Input/output error)."
    with pytest.raises(UnicodeDecodeError) as caught:
        "가".encode("cp949").decode("utf-8")
    assert explain_read_failure(caught.value).startswith("UTF-8 형식이 아닌 글자가 있습니다.")
    assert explain_read_failure(AttributeError(f"{_SECRET!r} has no attribute 'get'")) == "형식이 올바르지 않습니다(AttributeError)."

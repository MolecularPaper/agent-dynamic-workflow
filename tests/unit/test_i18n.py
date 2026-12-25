"""The texts ADW shows (``src/i18n.py``) and the catalogs they are read from (``src/locales``)."""

from __future__ import annotations

import json
import re

import pytest

from src.i18n import (
    DEFAULT_LANGUAGE,
    LANGUAGES,
    catalog_text,
    language,
    language_for,
    languages,
    set_language,
    t,
    texts,
)

_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
_HANGUL = re.compile(r"[가-힣]")
_PLAIN_FORM = re.compile(r"[가-힣]+(?<!니)다\.")  # a sentence ending of the documents (-한다, -이다)


def _placeholders(text: str) -> set[str]:
    return set(_PLACEHOLDER.findall(text))


def test_a_text_is_read_by_its_dotted_key_in_the_language_of_the_program():
    assert language() == "ko" and t("common.save") == "저장"
    set_language("en")
    assert language() == "en" and t("common.save") == "Save"
    with pytest.raises(ValueError):
        set_language("fr")
    assert language() == "en"


def test_a_placeholder_is_replaced_by_the_value_of_its_name():
    assert t("actions.save_secret", name="A_KEY") == "A_KEY 저장"
    assert t("actions.failed", label="저장", error="x {{label}}") == "저장 실패: x {{label}}"  # a value is not read again
    assert "models:" in t("errors.catalog.shape", path="/p/models.yaml", key="models")  # a placeholder named key
    with pytest.raises(KeyError):
        t("actions.save_secret")  # a text is never shown with a hole in it
    with pytest.raises(KeyError):
        t("no.such.text")


def test_the_language_of_a_computer_is_the_first_of_its_locales_that_has_a_catalog():
    assert language_for(["ko-KR"]) == "ko" and language_for(["ko_KR.UTF-8"]) == "ko" and language_for(["KO"]) == "ko"
    assert language_for(["en_US.UTF-8"]) == "en" and language_for(["en"]) == "en"
    assert language_for(["ja_JP.UTF-8", "ko_KR", "en_US"]) == "ko"
    assert language_for(["sr_RS@latin", " en-GB "]) == "en"
    assert DEFAULT_LANGUAGE == "en"
    assert language_for(["ja-JP"]) == DEFAULT_LANGUAGE and language_for([]) == DEFAULT_LANGUAGE
    assert language_for(["korean"]) == DEFAULT_LANGUAGE  # a name is not matched by its first letters


def test_the_language_list_names_each_language_in_that_language():
    assert languages() == [{"code": "ko", "name": "한국어"}, {"code": "en", "name": "English"}]
    assert [item["code"] for item in languages()] == list(LANGUAGES)
    set_language("en")
    assert languages()[0]["name"] == "한국어"  # the same in every language of the program


def test_a_catalog_is_nested_objects_of_texts():
    def check(node: object, path: str) -> None:
        assert isinstance(node, dict) and node, path
        for name, value in node.items():
            if isinstance(value, dict):
                check(value, f"{path}.{name}")
            else:
                assert isinstance(value, str) and value.strip() == value and value, f"{path}.{name}"

    for code in LANGUAGES:
        check(json.loads(catalog_text(code)), code)
    with pytest.raises(KeyError):
        catalog_text("../secrets")


def test_the_catalogs_hold_the_same_texts():
    """A text added in one language is added in the other, with the same values and, for a tooltip, the same
    lines."""
    korean, english = texts("ko"), texts("en")
    assert sorted(set(korean) ^ set(english)) == []
    assert {key for key in korean if _placeholders(korean[key]) != _placeholders(english[key])} == set()
    assert {key for key in korean if korean[key].count("\n") != english[key].count("\n")} == set()
    assert {key for key, text in english.items() if _HANGUL.search(text) and key != "language.name"} == set()


def test_no_korean_text_is_a_sentence_in_the_plain_form():
    """The texts of the screens are polite sentences: none ends in the plain form of the documents."""
    assert {key: text for key, text in texts("ko").items() if _PLAIN_FORM.search(text)} == {}

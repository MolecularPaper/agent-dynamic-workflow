"""The text ADW shows to the operator. Each language has one catalog, ``src/locales/<language>.json``: nested
objects whose leaves are the texts, read with a dotted key (``settings.language.label``). ``{{name}}`` in a
text is replaced by the value passed as ``name``. The dashboard page reads the same files."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from functools import cache
from importlib import resources

LANGUAGES = ("ko", "en")
DEFAULT_LANGUAGE = "en"  # the language of a computer whose own language has no catalog

_PACKAGE = "src.locales"
_FILE_SUFFIX = ".json"
_KEY_SEPARATOR = "."
_NAME_KEY = "language.name"  # what a language calls itself: the language list shows it
_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
_LOCALE_PARTS = re.compile(r"[-_.@]")  # ko-KR, en_US.UTF-8, sr_RS@latin: the language is the first part

_current = DEFAULT_LANGUAGE


def catalog_text(language: str) -> str:
    """The catalog file of ``language`` as it is stored. KeyError for a language without a catalog."""
    if language not in LANGUAGES:
        raise KeyError(language)
    return resources.files(_PACKAGE).joinpath(language + _FILE_SUFFIX).read_text(encoding="utf-8")


def _leaves(node: Mapping[str, object], prefix: str = "") -> Iterator[tuple[str, str]]:
    for name, value in node.items():
        if isinstance(value, Mapping):
            yield from _leaves(value, prefix + name + _KEY_SEPARATOR)
        else:
            yield prefix + name, str(value)


@cache
def texts(language: str) -> Mapping[str, str]:
    """Every text of ``language`` by its dotted key."""
    return dict(_leaves(json.loads(catalog_text(language))))


def language() -> str:
    """The language ``t`` answers in."""
    return _current


def set_language(code: str) -> None:
    """Make ``code`` the language of every text produced from now on. ValueError for an unknown language."""
    global _current
    if code not in LANGUAGES:
        raise ValueError(code)
    _current = code


def language_for(locales: Iterable[str]) -> str:
    """The language of the first of ``locales`` (``ko-KR``, ``en_US.UTF-8``) that has a catalog, else
    ``DEFAULT_LANGUAGE``."""
    for name in locales:
        code = _LOCALE_PARTS.split(name.strip(), maxsplit=1)[0].lower()
        if code in LANGUAGES:
            return code
    return DEFAULT_LANGUAGE


def languages() -> list[dict[str, str]]:
    """Every language with the name it gives itself, in the order the language list shows them."""
    return [{"code": code, "name": texts(code)[_NAME_KEY]} for code in LANGUAGES]


def t(key: str, /, **values: object) -> str:
    """The text of ``key`` in the current language, each ``{{name}}`` replaced by ``values[name]``. KeyError for
    an unknown key and for a placeholder without a value. ``key`` is positional only: a text may have a
    placeholder of that name."""
    return _PLACEHOLDER.sub(lambda match: str(values[match.group(1)]), texts(_current)[key])

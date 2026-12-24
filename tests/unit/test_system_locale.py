"""The locale of the computer (``src/desktop/system_locale.py``), which chooses the language of the first start."""

from __future__ import annotations

import ctypes
import subprocess
from types import SimpleNamespace

import pytest

from src.desktop import system_locale
from src.desktop.system_locale import system_locales

_VARIABLES = ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG")


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch):
    """Set the locale variables of the process to exactly the ones given."""
    def use(platform: str = "linux", **variables: str) -> None:
        monkeypatch.setattr(system_locale.sys, "platform", platform)
        for name in _VARIABLES:
            monkeypatch.delenv(name, raising=False)
        for name, value in variables.items():
            monkeypatch.setenv(name, value)

    return use


def test_the_first_locale_variable_that_is_set_decides(environment):
    environment(LANG="ko_KR.UTF-8")
    assert system_locales() == ["ko_KR.UTF-8"]
    environment(LANG="ko_KR.UTF-8", LC_MESSAGES="en_US.UTF-8")
    assert system_locales() == ["en_US.UTF-8"]
    environment(LANG="ko_KR.UTF-8", LC_MESSAGES="en_US.UTF-8", LC_ALL="ja_JP.UTF-8")
    assert system_locales() == ["ja_JP.UTF-8"]
    environment(LANG="ko_KR.UTF-8", LC_ALL="ja_JP.UTF-8", LANGUAGE="fr:ko:en")  # a list, the preferred one first
    assert system_locales() == ["fr", "ko", "en"]
    environment(LANG="ko_KR.UTF-8", LC_ALL="")  # an empty variable is not set
    assert system_locales() == ["ko_KR.UTF-8"]


def test_a_locale_that_names_no_language_is_left_out(environment):
    environment()
    assert system_locales() == []
    environment(LANG="C.UTF-8")
    assert system_locales() == []
    environment(LC_ALL="POSIX", LANG="ko_KR.UTF-8")  # LC_ALL decides although it names none
    assert system_locales() == []
    environment(LANGUAGE="C:ko")
    assert system_locales() == ["ko"]


def test_windows_is_asked_for_the_locale_name_of_the_user(environment, monkeypatch):
    asked: list[int] = []

    def get_user_default_locale_name(buffer, size: int) -> int:
        asked.append(size)
        buffer.value = "ko-KR"
        return len("ko-KR") + 1

    kernel32 = SimpleNamespace(GetUserDefaultLocaleName=get_user_default_locale_name)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)
    environment("win32", LANG="en_US.UTF-8")  # the variables of a POSIX shell are not read on Windows
    assert system_locales() == ["ko-KR"] and asked == [85]
    kernel32.GetUserDefaultLocaleName = lambda buffer, size: 0  # the call failed
    assert system_locales() == []
    monkeypatch.delattr(ctypes, "windll")  # no such library on this computer
    assert system_locales() == []


def test_macos_reads_the_system_settings_when_the_environment_names_no_locale(environment, monkeypatch):
    commands: list[tuple[str, ...]] = []
    answer = SimpleNamespace(returncode=0, stdout="ko_KR\n")

    def run(command, **options):
        commands.append(tuple(command))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(system_locale.subprocess, "run", run)
    environment("darwin", LANG="en_US.UTF-8")  # started from a terminal
    assert system_locales() == ["en_US.UTF-8"] and commands == []
    environment("darwin")  # started from Finder
    assert system_locales() == ["ko_KR"] and commands == [("defaults", "read", "-g", "AppleLocale")]
    answer = SimpleNamespace(returncode=1, stdout="")
    assert system_locales() == []
    answer = subprocess.TimeoutExpired("defaults", 5)
    assert system_locales() == []
    answer = FileNotFoundError("defaults")
    assert system_locales() == []

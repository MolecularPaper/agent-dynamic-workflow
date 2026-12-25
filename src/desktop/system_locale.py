"""The locale of the computer ADW runs on. It chooses the language of the first start, before the operator has
chosen one in the settings."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from collections.abc import Callable

# The order gettext reads them in (https://docs.python.org/3/library/gettext.html#gettext.find): the first
# variable that is set decides. LANGUAGE holds a list, the preferred language first.
_VARIABLES = ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG")
_LIST_SEPARATOR = ":"
_NO_LANGUAGE = ("C", "POSIX")  # locales that name no language

# The longest locale name with its terminating null: LOCALE_NAME_MAX_LENGTH
# (https://learn.microsoft.com/en-us/windows/win32/intl/locale-name-constants).
_WINDOWS_NAME_LENGTH = 85

_MACOS_COMMAND = ("defaults", "read", "-g", "AppleLocale")  # the locale of System Settings, for example ko_KR
_MACOS_TIMEOUT = 5.0  # seconds


def _environment_locales() -> list[str]:
    for variable in _VARIABLES:
        value = os.environ.get(variable)
        if value:
            return [name for name in value.split(_LIST_SEPARATOR) if name and name.split(".")[0] not in _NO_LANGUAGE]
    return []


def _windows_locales() -> list[str]:
    """The user's default locale name (``ko-KR``), from ``GetUserDefaultLocaleName`` of Kernel32."""
    name = ctypes.create_unicode_buffer(_WINDOWS_NAME_LENGTH)
    written = ctypes.windll.kernel32.GetUserDefaultLocaleName(name, _WINDOWS_NAME_LENGTH)  # type: ignore[attr-defined]
    return [name.value] if written else []


def _macos_locales() -> list[str]:
    """The environment of a terminal, else the locale of System Settings: a program started from Finder has
    no locale variables."""
    names = _environment_locales()
    if names:
        return names
    done = subprocess.run(_MACOS_COMMAND, capture_output=True, text=True, timeout=_MACOS_TIMEOUT, check=False)
    name = done.stdout.strip()
    return [name] if done.returncode == 0 and name else []


_READERS: dict[str, Callable[[], list[str]]] = {"win32": _windows_locales, "darwin": _macos_locales}


def system_locales() -> list[str]:
    """The locale names the computer reports, the preferred one first (``ko-KR``, ``en_US.UTF-8``). Empty when
    it reports none or cannot be asked."""
    try:
        return _READERS.get(sys.platform, _environment_locales)()
    except (OSError, AttributeError, subprocess.SubprocessError):
        return []

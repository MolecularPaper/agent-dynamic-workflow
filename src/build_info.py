"""Which build this program is: its version, the number of the workflow run that built it, the branch and the
commit it was built from, its build type and the platform it runs on.

``src/desktop/build.py`` writes the record into the executable. A program that runs from the sources has none.
"""

from __future__ import annotations

import json
import platform
import sys
from dataclasses import asdict, dataclass
from functools import cache
from typing import Any

from src.resources import BUILD_INFO, optional_text

RELEASE = "Release"  # build types: the file for users
DEBUG = "Debug"  # the file a debugger can attach to
_SYSTEMS = {"win32": "windows", "darwin": "macos", "linux": "linux"}  # sys.platform -> name in a target
_MACHINES = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}  # platform.machine() -> name


@dataclass(frozen=True)
class BuildInfo:
    version: str
    number: int | None  # run number of the build workflow; None for a build made outside the workflow
    branch: str
    commit: str
    build_type: str  # RELEASE or DEBUG
    target: str  # operating system and CPU, as ``target`` names them
    built_at: str  # UTC, ISO 8601

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def target(system: str = sys.platform, machine: str | None = None) -> str:
    """The platform an executable is built for and runs on, e.g. ``linux-x64`` or ``windows-x64``."""
    cpu = (machine or platform.machine()).lower()
    return f"{_SYSTEMS.get(system, system)}-{_MACHINES.get(cpu, cpu)}"


def parse(text: str) -> BuildInfo | None:
    """The record written as JSON; None when ``text`` is not one."""
    try:
        data = json.loads(text)
        number = data["number"]
        if number is not None and (isinstance(number, bool) or not isinstance(number, int)):
            return None
        return BuildInfo(number=number, **{name: str(data[name]) for name in
                                           ("version", "branch", "commit", "build_type", "target", "built_at")})
    except (ValueError, KeyError, TypeError):
        return None


@cache
def recorded() -> BuildInfo | None:
    """The record of this executable; None for a program that runs from the sources."""
    text = optional_text(BUILD_INFO)
    return parse(text) if text is not None else None

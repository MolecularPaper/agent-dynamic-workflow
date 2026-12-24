"""The version of the installed ADW package, as ADW reports it to the programs it talks to."""

from __future__ import annotations

from importlib import metadata

_DISTRIBUTION = "agent-dynamic-workflow"  # the installed package
_UNKNOWN_VERSION = "0"  # reported where the package metadata is not installed (a bundled executable)


def package_version() -> str:
    try:
        return metadata.version(_DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return _UNKNOWN_VERSION

"""The version of the installed ADW package, as ADW reports it to the programs it talks to."""

from __future__ import annotations

from importlib import metadata

from src.build_info import recorded

_DISTRIBUTION = "agent-dynamic-workflow"  # the installed package
_UNKNOWN_VERSION = "0"  # reported where neither the package metadata nor a build record exists


def package_version() -> str:
    """The version of the installed package; in an executable, which holds no package metadata, the version its
    build recorded."""
    try:
        return metadata.version(_DISTRIBUTION)
    except metadata.PackageNotFoundError:
        build = recorded()
        return build.version if build is not None else _UNKNOWN_VERSION

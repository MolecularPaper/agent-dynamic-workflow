"""The files packaged with ADW: the example configuration, the model catalog, the dashboard page, the changes of
the early versions and, in an executable, what the build recorded about itself."""

from __future__ import annotations

from importlib import resources

EXAMPLE_CONFIG = "adw.example.yaml"  # what ``init_project`` writes as the configuration of a project
MODEL_CATALOG = "models.yaml"
DASHBOARD_PAGE = "dashboard.html"
LEGACY_HISTORY = "history_legacy.json"  # the changes of the versions made before each task had a pull request
BUILD_INFO = "build_info.json"  # only in an executable: which build the file is (src/desktop/build.py)
HISTORY = "history.json"  # only in an executable: the changes of every version up to its build


def packaged_text(name: str) -> str:
    """The text of the packaged file ``name``."""
    return resources.files(__name__).joinpath(name).read_text(encoding="utf-8")


def optional_text(name: str) -> str | None:
    """The text of the packaged file ``name``; None when the package holds no such file."""
    try:
        return packaged_text(name)
    except FileNotFoundError:
        return None

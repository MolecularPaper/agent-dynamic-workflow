"""The files packaged with ADW: the example configuration, the model catalog and the dashboard page."""

from __future__ import annotations

from importlib import resources

EXAMPLE_CONFIG = "adw.example.yaml"  # what ``init_project`` writes as the configuration of a project
MODEL_CATALOG = "models.yaml"
DASHBOARD_PAGE = "dashboard.html"


def packaged_text(name: str) -> str:
    """The text of the packaged file ``name``."""
    return resources.files(__name__).joinpath(name).read_text(encoding="utf-8")

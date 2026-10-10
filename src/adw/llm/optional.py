"""Optional provider SDKs and whether they are importable here.

One table serves three places that must agree: the build script (``scripts/build_desktop.py`` collects the
installed ones into the executable and names the missing ones), the desktop status (``/api/app/status`` reports
``optional_sdks`` so the release smoke test can prove the executable itself imports the SDK, not just the build
machine) and the provider factory's error messages.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable

FindSpec = Callable[[str], object | None]

# import name, the extra that installs it, the provider kind it enables
OPTIONAL_SDKS: tuple[tuple[str, str, str], ...] = (
    ("claude_agent_sdk", "claude-code", "claude_code"),
    ("google.genai", "gemini", "gemini"),
)


def installed(module: str, find_spec: FindSpec = importlib.util.find_spec) -> bool:
    """Whether ``module`` can be imported (in a frozen executable: whether it was bundled)."""
    try:
        return find_spec(module) is not None
    except (ImportError, ValueError):  # a dotted name whose parent package is absent
        return False


def installed_sdks(find_spec: FindSpec = importlib.util.find_spec) -> dict[str, bool]:
    return {module: installed(module, find_spec) for module, _, _ in OPTIONAL_SDKS}

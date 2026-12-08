"""Optional provider SDKs and whether this process has them.

One table serves two questions that must agree on the module names: the build script asks whether the SDK is
*installed* on the build machine (``installed``: a ``find_spec`` probe, the package is then collected into the
executable), and the desktop status asks whether this process can *import* it (``importable``: a real import,
so in an executable it also proves the SDK's dependency tree was bundled). The release smoke test reads the
status, so it checks exactly the condition the ``claude_code`` provider tests at runtime start.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
from collections.abc import Callable

from src.llm.base import KIND_CLAUDE_CODE, KIND_GEMINI

log = logging.getLogger(__name__)

FindSpec = Callable[[str], object | None]
Probe = Callable[[str], bool]

# import name, the extra that installs it, the provider kind it enables
OPTIONAL_SDKS: tuple[tuple[str, str, str], ...] = (
    ("claude_agent_sdk", "claude-code", KIND_CLAUDE_CODE),
    ("google.genai", "gemini", KIND_GEMINI),
)


def installed(module: str, find_spec: FindSpec = importlib.util.find_spec) -> bool:
    """Whether ``module`` is present (build machine: installed; executable: bundled). Does not import the
    module itself, but ``find_spec`` of a dotted name imports the parent package."""
    try:
        return find_spec(module) is not None
    except Exception:  # noqa: BLE001 - a dotted name whose parent package is absent or fails to import
        return False


def importable(module: str) -> bool:
    """Whether ``module`` really imports here, dependencies included (the condition the providers test). A
    bundle that carries the SDK but dropped one of its dependencies passes ``installed`` and fails this.

    Any failure counts, not only ``ImportError``: the SDK's dependency tree runs third-party top-level code
    (e.g. ``jsonschema_specifications`` reads its ``schemas/`` data directory while importing), and a bundle
    that dropped such a file raises ``FileNotFoundError``. The status must report ``False`` then, never fail."""
    try:
        importlib.import_module(module)
    except Exception as exc:  # noqa: BLE001 - whatever the module's own code raises means "not importable here"
        # Present but not importable is a broken environment (a bundle that dropped a dependency or a data
        # file) and the exception is the only clue to what is missing, so it is a warning that the release
        # smoke test's app.log keeps; an extra that was simply not installed stays a debug record. Anything
        # other than ModuleNotFoundError means the module's own tree ran and failed, so it is present.
        absent = isinstance(exc, ModuleNotFoundError) and not installed(module)
        (log.debug if absent else log.warning)("optional SDK %s does not import: %s", module, exc)
        return False
    return True


def installed_sdks(probe: Probe = importable) -> dict[str, bool]:
    """``{module: probe(module)}`` for every optional SDK; the default probe is the real import."""
    return {module: probe(module) for module, _, _ in OPTIONAL_SDKS}

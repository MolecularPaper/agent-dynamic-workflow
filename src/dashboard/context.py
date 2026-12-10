"""What the dashboard's guard and route groups share: the values the server was configured with and the
runtime attached to it.

``DashboardServer`` owns the one ``DashboardContext`` of a server and writes it (its constructor,
``attach``/``detach`` and assignments to its public attributes). The guard and the route groups read it on
every request, so a change applies to the next request.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.secrets import SecretStore


@dataclass
class DashboardContext:
    rt: Any  # Runtime; None while no runtime is attached (the desktop app before start-up)
    live: bool  # the runtime's handlers run in this process (serve mode); otherwise it is only observed
    project_root: Path | None  # the project whose configuration is read and written; None until one is open
    secrets: SecretStore
    controller: Any  # the desktop ``AppController``; None for a server built around a runtime (the tests)

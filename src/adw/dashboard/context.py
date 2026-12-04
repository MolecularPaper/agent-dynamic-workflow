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

from adw.secrets import SecretStore


@dataclass
class DashboardContext:
    rt: Any  # Runtime; None while no runtime is attached (the desktop app before start-up)
    live: bool  # the runtime's handlers run in this process (``adw serve``); otherwise it is only observed
    host: str  # bind address, lowercased like the Host headers it is compared with
    allowed_hosts: list[str]  # host names of ``dashboard.allowed_hosts``, as ``request.url.host`` reports them
    token_env: str  # variable whose value network clients send in ``X-ADW-Token`` for actions
    project_root: Path | None  # the project whose configuration is read and written; None until one is open
    secrets: SecretStore
    controller: Any  # the desktop ``AppController``; None under the CLI

"""HTTP server of the admin dashboard (aiohttp, which discord.py already depends on).

This module holds the server's lifecycle (``start``, ``stop``), the runtime it serves (``attach``, ``detach``)
and the route table. The handlers are in the route groups:

- ``routes_pages.py``: ``/`` (the page), ``/api/overview``, ``/api/runs/{run}``, ``/api/runs/{run}/messages``
  (one page of its messages), ``/api/new-run`` (what the dialog of a new run offers), ``/api/org`` and
  ``POST /api/markdown`` (the preview of a Markdown text)
- ``routes_models.py``: ``/api/models`` (the catalog), ``/api/models/check`` and the action
  ``POST /api/models/sync``
- ``routes_actions.py``: the actions ``POST /api/runs`` (start), ``/api/runs/refresh`` and
  ``/api/runs/{run}/answer|cancel|resume|redeliver|hide|unhide|delete``
- ``routes_settings.py``: ``/api/settings`` and ``/api/secrets``
- ``routes_app.py``: ``/api/app/*``, the desktop application's panel: the project, the runtime, the language,
  ``/api/app/history`` (the changes of every version) and the actions ``POST /api/app/update/check|start|cancel|
  switch|auto`` of the update of the program (``/api/app/update/ready`` is asked by the new process of an update)

A request passes the checks in ``guard.py`` before it reaches a handler, and ``jsonapi.py`` turns a handler's
exception into a JSON error. The server can run without a runtime (the desktop app before a project is
configured): the paths in ``_NEEDS_RUNTIME`` answer 409 until ``attach()`` is called.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiohttp import web

from src.config import DASHBOARD_HOST, DASHBOARD_PORT
from src.dashboard.context import DashboardContext
from src.dashboard.guard import AccessGuard
from src.dashboard.hidden_runs import HiddenRuns
from src.dashboard.jsonapi import errors_as_json
from src.dashboard.routes_actions import ActionRoutes
from src.dashboard.routes_app import AppRoutes
from src.dashboard.routes_models import ModelRoutes
from src.dashboard.routes_pages import PageRoutes
from src.dashboard.routes_settings import SettingsRoutes
from src.dashboard.run_list import RunList
from src.desktop.handover import READY_PATH
from src.errors import SetupError
from src.i18n import t
from src.secrets import SecretStore

# Path prefixes of the routes that call the runtime: the guard answers them 409 while none is attached.
_NEEDS_RUNTIME = ("/api/overview", "/api/runs", "/api/new-run", "/api/org", "/api/models")


class _ContextAttribute:
    """A public attribute of ``DashboardServer`` that is stored in its ``DashboardContext``, where the guard and
    the route groups read it: assigning it on the server applies to the next request."""

    def __set_name__(self, owner: type, name: str) -> None:
        self._name = name

    def __get__(self, server: Any, owner: type | None = None) -> Any:
        return self if server is None else getattr(server._context, self._name)

    def __set__(self, server: Any, value: Any) -> None:
        setattr(server._context, self._name, value)


class DashboardServer:
    rt = _ContextAttribute()
    live = _ContextAttribute()
    project_root = _ContextAttribute()
    secrets = _ContextAttribute()
    controller = _ContextAttribute()

    def __init__(self, runtime=None, *, port: int = DASHBOARD_PORT, live: bool = True,
                 project_root: Path | None = None, secrets: SecretStore | None = None, controller=None):
        """``live``: the runtime's handlers run in this process (the serve mode of the desktop application);
        otherwise the dashboard only observes the messenger and git, and ``resume`` is not available.
        ``runtime`` may be None (desktop app before start-up): settings, secrets and the app panel work, the
        rest answers 409. ``controller`` is the desktop ``AppController`` (project choice, runtime start/stop).
        The server listens on the loopback address ``DASHBOARD_HOST`` only: it has no authentication."""
        self._context = DashboardContext(
            rt=runtime, live=live,
            project_root=project_root or (Path(runtime.git.repo) if runtime is not None else None),
            secrets=secrets or (controller.secrets if controller is not None else SecretStore()),
            controller=controller)
        self.port = port
        self.url: str | None = None
        self.run_list = RunList(self._context)
        hidden = HiddenRuns(self._context)
        self._pages = PageRoutes(self._context, self.run_list, hidden)
        models = ModelRoutes(self._context)
        actions = ActionRoutes(self._context, self.run_list, hidden)
        settings = SettingsRoutes(self._context)
        panel = AppRoutes(self._context, self.run_list)
        self._runner: web.AppRunner | None = None
        guard = AccessGuard(self._context, needs_runtime=_NEEDS_RUNTIME)
        self.app = web.Application(middlewares=[guard.middleware, errors_as_json])
        self.app.add_routes([
            web.get("/", self._pages.index),
            web.get("/locales/{language}.json", self._pages.texts),
            web.get("/api/overview", self._pages.overview),
            web.get("/api/runs/{run}", self._pages.run),
            web.get("/api/runs/{run}/messages", self._pages.messages),
            web.get("/api/new-run", self._pages.new_run),
            web.get("/api/org", self._pages.org),
            web.get("/api/models", models.models),
            web.get("/api/models/check", models.check),
            web.post("/api/models/sync", models.sync),
            web.post("/api/markdown", self._pages.markdown),
            web.post("/api/runs", actions.start_run),
            web.post("/api/runs/refresh", actions.refresh_runs),
            web.post("/api/runs/{run}/answer", actions.answer),
            web.post("/api/runs/{run}/cancel", actions.cancel),
            web.post("/api/runs/{run}/resume", actions.resume),
            web.post("/api/runs/{run}/redeliver", actions.redeliver),
            web.post("/api/runs/{run}/hide", actions.hide),
            web.post("/api/runs/{run}/unhide", actions.unhide),
            web.post("/api/runs/{run}/delete", actions.delete),
            web.get("/api/settings", settings.settings),
            web.post("/api/settings", settings.save_settings),
            web.get("/api/secrets", settings.secrets_status),
            web.post("/api/secrets", settings.save_secret),
            web.get("/api/app/status", panel.app_status),
            web.post("/api/app/project", panel.app_project),
            web.post("/api/app/runtime/start", panel.app_start),
            web.post("/api/app/runtime/stop", panel.app_stop),
            web.post("/api/app/runtime/restart", panel.app_restart),
            web.post("/api/app/fix", panel.app_fix),
            web.post("/api/app/language", panel.app_language),
            web.get("/api/app/history", panel.app_history),
            web.post("/api/app/update/check", panel.update_check),
            web.post("/api/app/update/start", panel.update_start),
            web.post("/api/app/update/cancel", panel.update_cancel),
            web.post("/api/app/update/switch", panel.update_switch),
            web.post("/api/app/update/auto", panel.update_auto),
            web.post(READY_PATH, panel.update_ready),
            web.get("/api/app/browse", panel.app_browse),
            web.post("/api/app/pick-folder", panel.app_pick_folder),
        ])

    def attach(self, runtime, *, live: bool) -> None:
        """Serve ``runtime`` from now on (desktop app: the runtime was started after the server)."""
        self.rt, self.live = runtime, live
        self.project_root = Path(runtime.git.repo)
        self.run_list.reset()  # the list and the rows of a previous runtime (another project or messenger)
        self._pages.reset()

    def detach(self) -> None:
        self.rt = None
        self.run_list.reset()
        self._pages.reset()

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> str:
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, DASHBOARD_HOST, self.port)
        try:
            await site.start()
        except OSError as exc:  # e.g. the port of another adw process: one line, like every other startup failure
            await self._runner.cleanup()
            self._runner = None
            raise SetupError(t("errors.setup.port_in_use", host=DASHBOARD_HOST, port=self.port, reason=exc)) from exc
        self.port = self._runner.addresses[0][1]  # the port the system chose when 0 was asked for
        self.url = f"http://{DASHBOARD_HOST}:{self.port}/"
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

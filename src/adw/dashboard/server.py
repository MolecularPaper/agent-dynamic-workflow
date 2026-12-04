"""HTTP server of the admin dashboard (aiohttp, which discord.py already depends on).

Endpoints: ``/`` (the page), ``/api/overview``, ``/api/runs/{run}``, ``/api/org``, ``/api/models``, and
the actions ``POST /api/runs`` (start), ``/api/runs/{run}/answer|cancel|resume``. Actions go through the
same ``Runtime`` methods as the slash commands, so they are messenger posts like everything else.
``/api/settings`` reads and writes ``.adw/config.yaml`` and ``/api/secrets`` the secret store (status
only, never values); ``/api/app/*`` is the desktop application's panel (project, runtime start/stop).
The server can run without a runtime (the desktop app before a project is configured): the endpoints
above that need one answer 409 until ``attach()`` is called.

The checks a request passes before it reaches one of these endpoints are in ``guard.py``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from aiohttp import web

from adw.config import (
    CONFIG_PATH,
    DASHBOARD_HOST,
    DASHBOARD_PORT,
    DASHBOARD_TOKEN_ENV,
    LOOPBACK_HOSTS,
)
from adw.dashboard.context import DashboardContext
from adw.dashboard.guard import AccessGuard, host_of
from adw.dashboard.jsonapi import errors_as_json, json_object
from adw.dashboard.routes_actions import ActionRoutes
from adw.dashboard.routes_pages import PageRoutes
from adw.dashboard.routes_settings import SettingsRoutes
from adw.dashboard.run_list import RunList
from adw.errors import SetupError
from adw.secrets import SecretStore

log = logging.getLogger(__name__)
_WILDCARD = frozenset({"", "0.0.0.0", "::", "[::]"})  # bind addresses that listen on every interface
# Path prefixes of the routes that call the runtime: the guard answers them 409 while none is attached.
_NEEDS_RUNTIME = ("/api/overview", "/api/runs", "/api/org", "/api/models")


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
    host = _ContextAttribute()
    allowed_hosts = _ContextAttribute()
    token_env = _ContextAttribute()
    project_root = _ContextAttribute()
    secrets = _ContextAttribute()
    controller = _ContextAttribute()

    def __init__(self, runtime=None, *, host: str = DASHBOARD_HOST, port: int = DASHBOARD_PORT, live: bool = True,
                 allowed_hosts: list[str] | None = None, project_root: Path | None = None,
                 secrets: SecretStore | None = None, controller=None, token_env: str = DASHBOARD_TOKEN_ENV):
        """``live``: the runtime's handlers run in this process (``adw serve``); otherwise the dashboard
        only observes the messenger and git, and ``resume`` is not available. ``runtime`` may be None
        (desktop app before start-up): settings, secrets and the app panel work, the rest answers 409.
        ``controller`` is the desktop ``AppController`` (project choice, runtime start/stop). ``token_env``
        names the variable whose value network clients must send in ``X-ADW-Token`` for actions."""
        self._context = DashboardContext(
            rt=runtime, live=live, host=host.strip().lower(),
            allowed_hosts=[h for h in (host_of(e) for e in allowed_hosts or [] if e.strip()) if h],
            token_env=token_env,
            project_root=project_root or (Path(runtime.git.repo) if runtime is not None else None),
            secrets=secrets or (controller.secrets if controller is not None else SecretStore()),
            controller=controller)
        self.port = port
        self._bad_hosts = [e for e in allowed_hosts or [] if e.strip() and host_of(e) is None]
        self.url: str | None = None
        self.run_list = RunList(self._context)
        self._pages = PageRoutes(self._context, self.run_list)
        actions = ActionRoutes(self._context, self.run_list)
        settings = SettingsRoutes(self._context)
        self._runner: web.AppRunner | None = None
        guard = AccessGuard(self._context, needs_runtime=_NEEDS_RUNTIME)
        self.app = web.Application(middlewares=[guard.middleware, errors_as_json])
        self.app.add_routes([
            web.get("/", self._pages.index),
            web.get("/api/overview", self._pages.overview),
            web.get("/api/runs/{run}", self._pages.run),
            web.get("/api/org", self._pages.org),
            web.get("/api/models", self._pages.models),
            web.post("/api/runs", actions.start_run),
            web.post("/api/runs/refresh", actions.refresh_runs),
            web.post("/api/runs/{run}/answer", actions.answer),
            web.post("/api/runs/{run}/cancel", actions.cancel),
            web.post("/api/runs/{run}/resume", actions.resume),
            web.post("/api/runs/{run}/redeliver", actions.redeliver),
            web.get("/api/settings", settings.settings),
            web.post("/api/settings", settings.save_settings),
            web.get("/api/secrets", settings.secrets_status),
            web.post("/api/secrets", settings.save_secret),
            web.get("/api/app/status", self.app_status),
            web.post("/api/app/project", self.app_project),
            web.post("/api/app/runtime/start", self.app_start),
            web.post("/api/app/runtime/stop", self.app_stop),
            web.post("/api/app/runtime/restart", self.app_restart),
            web.get("/api/app/browse", self.app_browse),
            web.post("/api/app/pick-folder", self.app_pick_folder),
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
        if self._bad_hosts:
            raise SetupError(f"dashboard.allowed_hosts entries without a host name: {self._bad_hosts}")
        if self.host in _WILDCARD and not self.allowed_hosts:
            raise SetupError(f"dashboard.host {self.host!r} accepts connections from the network: set "
                             "dashboard.allowed_hosts to the addresses browsers will use (every other Host "
                             "header is refused), or keep the loopback address")
        if self.host not in LOOPBACK_HOSTS:
            log.warning("dashboard on %s is reachable from the network and has no authentication", self.host)
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        try:
            await site.start()
        except OSError as exc:  # e.g. the port of another adw process: one line, like every other startup failure
            await self._runner.cleanup()
            self._runner = None
            raise SetupError(f"dashboard cannot listen on {self.host}:{self.port} ({exc}); another adw process "
                             "may already serve it: stop it or set dashboard.port") from exc
        host, port = self._runner.addresses[0][:2]
        self.port = port
        shown = self.allowed_hosts[0] if self.host in _WILDCARD else host  # both without brackets or port
        self.url = f"http://{'[' + shown + ']' if ':' in shown else shown}:{port}/"
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------------ desktop app panel
    def _app_status(self) -> dict[str, Any]:
        if self.controller is not None:
            return self.controller.status()
        return {"desktop": False, "project": str(self.project_root) if self.project_root else None,
                "config_exists": bool(self.project_root and (self.project_root / CONFIG_PATH).exists()),
                "config_ok": True, "config_error": None, "created": [],
                "runtime": {"state": "running" if self.rt is not None else "stopped",
                            "mode": "serve" if self.live else "observe", "running": self.rt is not None,
                            "error": None},
                "native_dialog": False, "secrets_path": str(self.secrets.path)}

    async def app_status(self, request: web.Request) -> web.Response:
        status = self._app_status()
        status["live"] = self.live and self.rt is not None
        return web.json_response(status)

    def _controller(self):
        if self.controller is None:
            raise web.HTTPConflict(text='{"error": "not the desktop application: the project and the runtime are '
                                        'fixed by the command line (adw serve / adw dashboard)"}',
                                   content_type="application/json")
        return self.controller

    async def app_project(self, request: web.Request) -> web.Response:
        body = await json_object(request)
        status = await self._controller().open_project(str(body.get("path", "")))
        return web.json_response({"result": f"project {status['project']} opened"
                                            + (f" (created {', '.join(status['created'])})" if status["created"] else ""),
                                 **status})

    async def app_start(self, request: web.Request) -> web.Response:
        body = await json_object(request)
        status = await self._controller().start_runtime(body.get("mode"))
        return web.json_response({"result": "runtime starting", **status})

    async def app_stop(self, request: web.Request) -> web.Response:
        return web.json_response({"result": "runtime stopped", **await self._controller().stop_runtime()})

    async def app_restart(self, request: web.Request) -> web.Response:
        return web.json_response({"result": "runtime restarting", **await self._controller().restart_runtime()})

    async def app_browse(self, request: web.Request) -> web.Response:
        return web.json_response(self._controller().browse(request.query.get("path")))

    async def app_pick_folder(self, request: web.Request) -> web.Response:
        return web.json_response({"path": await self._controller().pick_folder()})

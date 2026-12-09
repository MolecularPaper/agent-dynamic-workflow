"""Panel of the desktop application: ``/api/app/*`` reports the state of the application and passes the
operator's choices (project folder, runtime start, stop and restart, folder picker) to the ``AppController``.

Under the CLI there is no controller: the status is derived from what the server serves, and the other routes
answer 409.
"""

from __future__ import annotations

from typing import Any

from aiohttp import web

from src.config import CONFIG_PATH
from src.dashboard.context import DashboardContext
from src.dashboard.jsonapi import json_object
from src.desktop.controller import OBSERVE, RUNNING, SERVE, STOPPED


class AppRoutes:
    def __init__(self, context: DashboardContext):
        self._context = context

    def _app_status(self) -> dict[str, Any]:
        if self._context.controller is not None:
            return self._context.controller.status()
        return {"desktop": False, "project": str(self._context.project_root) if self._context.project_root else None,
                "config_exists": bool(self._context.project_root and (self._context.project_root / CONFIG_PATH).exists()),
                "config_ok": True, "config_error": None, "created": [],
                "runtime": {"state": RUNNING if self._context.rt is not None else STOPPED,
                            "mode": SERVE if self._context.live else OBSERVE, "running": self._context.rt is not None,
                            "error": None},
                "native_dialog": False, "secrets_path": str(self._context.secrets.path)}

    async def app_status(self, request: web.Request) -> web.Response:
        status = self._app_status()
        status["live"] = self._context.live and self._context.rt is not None
        return web.json_response(status)

    def _controller(self):
        if self._context.controller is None:
            raise web.HTTPConflict(text='{"error": "not the desktop application: the project and the runtime are '
                                        'fixed by the command line (adw serve / adw dashboard)"}',
                                   content_type="application/json")
        return self._context.controller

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

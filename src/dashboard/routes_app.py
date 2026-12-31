"""Panel of the desktop application: ``/api/app/*`` reports the state of the application and passes the
operator's choices (project folder, runtime start, stop and restart, folder picker, the remedy of a diagnosed
problem, the language of the program, the update of the program) to the ``AppController``.

A server built around a runtime (the tests) has no controller: the status is derived from what the server
serves, and the other routes answer 409.
"""

from __future__ import annotations

from typing import Any

from aiohttp import web

from src.config import CONFIG_PATH
from src.dashboard.context import DashboardContext
from src.dashboard.jsonapi import error_text, json_object
from src.dashboard.run_list import RunList
from src.desktop.controller import OBSERVE, RUNNING, SERVE, STOPPED
from src.i18n import language, languages, t

_TOKEN = "token"  # the field of the request a new process of the program proves itself with


class AppRoutes:
    def __init__(self, context: DashboardContext, run_list: RunList):
        self._context = context
        self._run_list = run_list

    def _app_status(self) -> dict[str, Any]:
        if self._context.controller is not None:
            return self._context.controller.status()
        return {"desktop": False, "language": language(), "languages": languages(),
                "project": str(self._context.project_root) if self._context.project_root else None,
                "config_exists": bool(self._context.project_root and (self._context.project_root / CONFIG_PATH).exists()),
                "config_ok": True, "config_error": None, "created": [],
                "runtime": {"state": RUNNING if self._context.rt is not None else STOPPED,
                            "mode": SERVE if self._context.live else OBSERVE, "running": self._context.rt is not None,
                            "error": None, "problems": []},
                "native_dialog": False, "secrets_path": str(self._context.secrets.path)}

    async def app_status(self, request: web.Request) -> web.Response:
        status = self._app_status()
        status["live"] = self._context.live and self._context.rt is not None
        return web.json_response(status)

    def _controller(self):
        if self._context.controller is None:
            raise web.HTTPConflict(text=error_text(t("errors.api.no_controller")),
                                   content_type="application/json")
        return self._context.controller

    async def app_project(self, request: web.Request) -> web.Response:
        body = await json_object(request)
        status = await self._controller().open_project(str(body.get("path", "")))
        if status["created"]:
            result = t("results.project_created", project=status["project"], files=", ".join(status["created"]))
        else:
            result = t("results.project_opened", project=status["project"])
        return web.json_response({"result": result, **status})

    async def app_start(self, request: web.Request) -> web.Response:
        body = await json_object(request)
        status = await self._controller().start_runtime(body.get("mode"))
        return web.json_response({"result": t("results.runtime_starting"), **status})

    async def app_stop(self, request: web.Request) -> web.Response:
        return web.json_response({"result": t("results.runtime_stopped"), **await self._controller().stop_runtime()})

    async def app_restart(self, request: web.Request) -> web.Response:
        return web.json_response({"result": t("results.runtime_restarting"), **await self._controller().restart_runtime()})

    async def app_fix(self, request: web.Request) -> web.Response:
        """Carry out a remedy of a diagnosed problem: ``id`` names it, ``run`` and ``code`` the stopped work it
        is for. Nothing else of the request reaches the remedy, and ``run`` only when it is a run of the list:
        the remedy fetches the history of the run it is given from the messenger."""
        body = await json_object(request)
        action, run, code = (body.get(key) for key in ("id", "run", "code"))
        if not isinstance(action, str) or not all(value is None or isinstance(value, str) for value in (run, code)):
            raise ValueError(t("errors.api.bad_fix_request"))
        controller = self._controller()
        if run is not None and self._context.rt is not None:  # with no runtime the remedy refuses before any lookup
            await self._run_list.require(run)
        return web.json_response(await controller.fix(action, run, code))

    async def app_language(self, request: web.Request) -> web.Response:
        body = await json_object(request)
        status = await self._controller().change_language(body.get("language"))
        name = next(item["name"] for item in status["languages"] if item["code"] == status["language"])
        return web.json_response({"result": t("results.language_changed", name=name), **status})

    # ------------------------------------------------------------------ update of the program
    async def update_check(self, request: web.Request) -> web.Response:
        """Look for a newer build now."""
        await json_object(request)
        controller = self._controller()
        found = await controller.updater.check()
        result = t("results.update_found") if found is not None else t("results.update_none")
        return web.json_response({"result": result, **controller.status()})

    async def update_start(self, request: web.Request) -> web.Response:
        await json_object(request)
        controller = self._controller()
        controller.updater.apply()
        return web.json_response({"result": t("results.update_started"), **controller.status()})

    async def update_cancel(self, request: web.Request) -> web.Response:
        await json_object(request)
        controller = self._controller()
        await controller.updater.cancel()
        return web.json_response({"result": t("results.update_cancelled"), **controller.status()})

    async def update_switch(self, request: web.Request) -> web.Response:
        """Do not wait for the turns that still run."""
        await json_object(request)
        controller = self._controller()
        controller.updater.switch_now()
        return web.json_response({"result": t("results.update_switching"), **controller.status()})

    async def update_auto(self, request: web.Request) -> web.Response:
        """``enabled``: look for newer builds from time to time."""
        body = await json_object(request)
        status = self._controller().set_update_check(body.get("enabled"))
        result = t("results.update_auto_on") if status["update"]["auto"] else t("results.update_auto_off")
        return web.json_response({"result": result, **status})

    async def update_ready(self, request: web.Request) -> web.Response:
        """The process an update started says that it is ready: it sends the value this process gave it. Asked
        by that process, never by the page."""
        body = await json_object(request)
        if not self._controller().updater.ready(body.get(_TOKEN)):
            raise web.HTTPForbidden(text=error_text(t("errors.update.not_expected")), content_type="application/json")
        return web.json_response({})

    async def app_history(self, request: web.Request) -> web.Response:
        """The versions of the program with their changes, and the changes of the newer build."""
        return web.json_response(await self._controller().updater.history())

    async def app_browse(self, request: web.Request) -> web.Response:
        return web.json_response(self._controller().browse(request.query.get("path")))

    async def app_pick_folder(self, request: web.Request) -> web.Response:
        return web.json_response({"path": await self._controller().pick_folder()})

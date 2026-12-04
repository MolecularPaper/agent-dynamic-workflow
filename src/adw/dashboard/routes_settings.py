"""Settings and secrets of the open project: ``/api/settings`` reads and writes ``.adw/config.yaml`` as a typed
form (``settings.py`` builds and validates it), and ``/api/secrets`` reports and changes the secret store
(status only, never values).

Reading works on every dashboard; writing is for a dashboard on the loopback address only.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from aiohttp import web

from adw.config import CONFIG_PATH, LOOPBACK_HOSTS, AdwConfig, unknown_keys
from adw.dashboard.context import DashboardContext
from adw.dashboard.jsonapi import json_object
from adw.dashboard.settings import config_json, form_sections, save_config, unvalidated_config
from adw.errors import SetupError
from adw.secrets import secret_names


class SettingsRoutes:
    def __init__(self, context: DashboardContext):
        self._context = context

    def _root(self) -> Path:
        if self._context.project_root is None:
            raise web.HTTPConflict(text='{"error": "no project is open"}', content_type="application/json")
        return self._context.project_root

    def _config(self) -> AdwConfig:
        return AdwConfig.load(self._root())

    def _config_or_defaults(self) -> AdwConfig:
        """For the secrets page: a configuration file that cannot be read must not lock the keys away too
        (the default variable names are offered until the file is repaired in the settings form)."""
        root = self._root()
        try:
            return AdwConfig.load(root)
        except SetupError:
            return AdwConfig(project=root.name)

    def _restart_required(self) -> bool:
        return self._context.rt is not None

    def _writable(self) -> None:
        """Writing the configuration and the secrets is for the desktop application and a dashboard on the
        loopback address only. A dashboard exposed to the network (0.0.0.0 + allowed_hosts) has no
        authentication, and the configuration is what bounds Worker commands, the sandbox and the final
        checks: rewriting it from the network would turn every run into command execution on the host, so not
        even the action token (``AccessGuard._network_action_denied``) opens it."""
        if self._context.host not in LOOPBACK_HOSTS:  # the desktop app always binds the loopback address
            raise web.HTTPForbidden(text='{"error": "settings and secrets are read-only on a dashboard that is '
                                         'reachable from the network: edit .adw/config.yaml and the environment on '
                                         'the host, or use the desktop application"}', content_type="application/json")

    async def settings(self, request: web.Request) -> web.Response:
        """The configuration file as a typed form (values of the file, not of the running runtime)."""
        root = self._root()
        warnings: list[str] = []
        try:
            cfg = AdwConfig.load(root)
            error, data = None, config_json(cfg)
            raw = yaml.safe_load((root / CONFIG_PATH).read_text(encoding="utf-8")) if (root / CONFIG_PATH).exists() else {}
            if isinstance(raw, dict):  # a typo in the file is not an error, but saving the form would drop it
                warnings = [f"알 수 없는 항목 {k}: 파일에서 무시되며 저장하면 사라집니다" for k in unknown_keys(AdwConfig, raw)]
        except SetupError as exc:
            # The form carries the file's own values (over defaults) plus the error, so one bad item is
            # repaired in place; saving then needs the explicit overwrite below.
            cfg, error = AdwConfig(project=root.name), str(exc)
            data = unvalidated_config(root, cfg)
        return web.json_response({
            "path": str(root / CONFIG_PATH), "exists": (root / CONFIG_PATH).exists(), "error": error,
            "warnings": warnings, "config": data, "form": form_sections(cfg, data),
            "restart_required": self._restart_required(),
        })

    async def save_settings(self, request: web.Request) -> web.Response:
        self._writable()
        body = await json_object(request)
        root = self._root()
        if (root / CONFIG_PATH).exists() and not body.get("overwrite"):
            try:
                AdwConfig.load(root)
            except SetupError as exc:
                # The form was drawn from defaults, not from this file: writing it back would silently replace
                # every setting the operator had. Only an explicit overwrite (after the page asked) does that.
                return web.json_response({"error": f"the current {CONFIG_PATH} cannot be read ({exc}); saving would "
                                                   "replace it with the form's values", "needs_overwrite": True},
                                         status=409)
        data = body.get("config")
        if not isinstance(data, dict):
            return web.json_response({"error": "config must be an object"}, status=400)
        cfg = save_config(root, data)
        return web.json_response({"result": f"{CONFIG_PATH} saved", "config": config_json(cfg),
                                 "form": form_sections(cfg), "restart_required": self._restart_required()})

    async def secrets_status(self, request: web.Request) -> web.Response:
        """Which of the variables the configuration names are set, and from where; never the values. A file
        that cannot be read is reported (``error``) with no rows, so the page can offer to move it aside."""
        cfg = self._config_or_defaults()
        try:
            rows, problems, error = self._context.secrets.status(cfg), self._context.secrets.problems(), None
        except SetupError as exc:
            rows, problems, error = [], [], str(exc)
        return web.json_response({"path": str(self._context.secrets.path), "secrets": rows, "problems": problems,
                                 "error": error, "restart_required": self._restart_required()})

    async def save_secret(self, request: web.Request) -> web.Response:
        self._writable()
        body = await json_object(request)
        if body.get("reset"):  # the file cannot be read: move it aside so the store is usable again
            aside = self._context.secrets.discard_broken()
            if self._context.controller is not None:
                self._context.controller.export_secrets()
            return web.json_response({"result": f"moved the unreadable file to {aside}" if aside else
                                      "the file is readable; nothing was moved",
                                      "secrets": self._context.secrets.status(self._config_or_defaults()),
                                      "restart_required": self._restart_required()})
        name = str(body.get("name", ""))
        allowed = secret_names(self._config_or_defaults())
        if name not in allowed:
            return web.json_response({"error": f"{name!r} is not a variable the configuration refers to "
                                               f"(allowed: {sorted(allowed)})"}, status=400)
        if body.get("delete"):
            if not self._context.secrets.delete(name):
                return web.json_response({"error": f"{name} is not stored here (set in the environment of this "
                                                   "process, or not at all)"}, status=409)
            result = f"{name} removed"
        else:
            self._context.secrets.set(name, str(body.get("value", "")))
            result = f"{name} saved"
        return web.json_response({"result": result, "secrets": self._context.secrets.status(self._config_or_defaults()),
                                 "restart_required": self._restart_required()})

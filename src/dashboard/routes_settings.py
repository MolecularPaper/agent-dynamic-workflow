"""Settings and secrets of the open project: ``/api/settings`` reads and writes ``.adw/config.yaml`` as a typed
form (``settings.py`` builds and validates it), and ``/api/secrets`` reports and changes the secret store
(status only, never values).
"""

from __future__ import annotations

from pathlib import Path

import yaml
from aiohttp import web

from src.config import CONFIG_PATH, AdwConfig, unknown_keys
from src.dashboard.context import DashboardContext
from src.dashboard.jsonapi import error_text, json_object
from src.dashboard.settings import config_json, form_sections, save_config, unvalidated_config
from src.errors import SetupError
from src.i18n import t
from src.secrets import secret_names


class SettingsRoutes:
    def __init__(self, context: DashboardContext):
        self._context = context

    def _root(self) -> Path:
        if self._context.project_root is None:
            raise web.HTTPConflict(text=error_text(t("errors.api.no_project")),
                                   content_type="application/json")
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

    async def settings(self, request: web.Request) -> web.Response:
        """The configuration file as a typed form (values of the file, not of the running runtime)."""
        root = self._root()
        warnings: list[str] = []
        try:
            cfg = AdwConfig.load(root)
            error, data = None, config_json(cfg)
            raw = yaml.safe_load((root / CONFIG_PATH).read_text(encoding="utf-8")) if (root / CONFIG_PATH).exists() else {}
            if isinstance(raw, dict):  # a typo in the file is not an error, but saving the form would drop it
                warnings = [t("settings.warnings.unknown_key", name=k) for k in unknown_keys(AdwConfig, raw)]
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
        body = await json_object(request)
        root = self._root()
        if (root / CONFIG_PATH).exists() and not body.get("overwrite"):
            try:
                AdwConfig.load(root)
            except SetupError as exc:
                # The form was drawn from defaults, not from this file: writing it back would silently replace
                # every setting the operator had. Only an explicit overwrite (after the page asked) does that.
                return web.json_response({"error": t("errors.api.config_unreadable", reason=exc), "needs_overwrite": True},
                                         status=409)
        cfg = save_config(root, body.get("config"))  # anything but a mapping is refused there
        return web.json_response({"result": t("results.config_saved", path=CONFIG_PATH), "config": config_json(cfg),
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
        body = await json_object(request)
        if body.get("reset"):  # the file cannot be read: move it aside so the store is usable again
            aside = self._context.secrets.discard_broken()
            if self._context.controller is not None:
                self._context.controller.export_secrets()
            result = t("results.secrets_file_moved", path=aside) if aside else t("results.secrets_file_readable")
            return web.json_response({"result": result,
                                      "secrets": self._context.secrets.status(self._config_or_defaults()),
                                      "restart_required": self._restart_required()})
        name = str(body.get("name", ""))
        allowed = secret_names(self._config_or_defaults())
        if name not in allowed:
            # without the name: it is whatever the request carried, possibly a key sent as the name
            error = t("errors.api.secret_name_unused", names=", ".join(sorted(allowed)))
            return web.json_response({"error": error}, status=400)
        if body.get("delete"):
            if not self._context.secrets.delete(name):
                return web.json_response({"error": t("errors.api.secret_not_stored", name=name)}, status=409)
            result = t("results.secret_removed", name=name)
        else:
            self._context.secrets.set(name, str(body.get("value", "")))
            result = t("results.secret_saved", name=name)
        return web.json_response({"result": result, "secrets": self._context.secrets.status(self._config_or_defaults()),
                                 "restart_required": self._restart_required()})

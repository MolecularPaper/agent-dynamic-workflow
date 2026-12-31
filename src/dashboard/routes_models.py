"""Model screen of the dashboard: the catalog the runtime routes with, a check of whether the organization can
be staffed from it, and the action that adds the model ids the providers list to the operator's catalog file.

The catalog and the check show what the attached runtime loaded when it started. The action writes the file
the next start reads, so what it adds is listed after the runtime is restarted.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from aiohttp import web

from src.agents.factory import catalog_file
from src.config import AdwConfig
from src.dashboard import data
from src.dashboard.context import DashboardContext
from src.domain.org import REGISTRY_PATH, OrgRegistry
from src.domain.seed import default_registry
from src.i18n import t
from src.llm.catalog import add_discovered_models
from src.secrets import redact

_CHECKED_REF = "HEAD"  # the registry the check staffs: the project's, not the one of a run
_LIST_MODELS_TIMEOUT = 30.0  # seconds a provider has to answer its model listing
_RUNTIME_CHANGED = "errors.api.runtime_changed"


class ModelRoutes:
    def __init__(self, context: DashboardContext):
        self._context = context

    async def models(self, request: web.Request) -> web.Response:
        cfg = self._context.rt.cfg
        available = {n for n, p in cfg.models.providers.items() if p.available()}
        return web.json_response({"management_model": cfg.models.management_model, "strategy": cfg.models.strategy,
                                 "models": data.catalog_rows(self._context.rt.catalog, available)})

    async def check(self, request: web.Request) -> web.Response:
        """Assign models to the organization of the project and report what cannot be assigned and what breaks
        the hierarchy. Nothing is written: the assignments are made on a registry read for this request."""
        rt = self._context.rt
        text = await rt.git.read_file(_CHECKED_REF, REGISTRY_PATH)
        org = OrgRegistry.from_yaml(text) if text else default_registry()
        return web.json_response({"ref": _CHECKED_REF, "from_registry": text is not None,
                                 **data.model_check(rt.router, org)})

    @staticmethod
    async def _listed(provider: Any) -> list[str]:
        return list(await asyncio.wait_for(provider.list_models(), _LIST_MODELS_TIMEOUT))

    async def sync(self, request: web.Request) -> web.Response:
        """Ask every provider of the runtime for its model ids and add the ones the catalog cannot route to
        yet to the operator's catalog file (``add_discovered_models``). A provider that cannot list its models is
        reported in ``errors`` and does not stop the others. The answers belong to the runtime that was attached
        when the request arrived: when another one is attached by the time they are in, or none, nothing is
        written (409)."""
        rt = self._context.rt
        providers = rt.executor.providers
        answers = await asyncio.gather(*(self._listed(p) for p in providers.values()), return_exceptions=True)
        if self._context.rt is not rt:  # the catalog file of the runtime attached now is not this request's
            return web.json_response({"error": t(_RUNTIME_CHANGED)}, status=409)
        discovered: dict[str, list[str]] = {}
        errors: dict[str, str] = {}
        for name, answer in zip(providers, answers, strict=True):
            if isinstance(answer, TimeoutError):
                errors[name] = t("errors.api.provider_timeout", seconds=format(_LIST_MODELS_TIMEOUT, "g"))
            elif isinstance(answer, Exception):
                errors[name] = redact(str(answer)) or type(answer).__name__
            elif isinstance(answer, BaseException):  # a cancelled request
                raise answer
            else:
                discovered[name] = answer
        root = Path(rt.git.repo)
        path = catalog_file(AdwConfig.load(root), root)  # the file the next start reads, not the running one's
        added = add_discovered_models(path, discovered, set(providers))
        result = t("results.models_added" if added else "results.no_models_added", count=len(added), path=path)
        return web.json_response({"result": result, "path": str(path),
                                 "added": added, "errors": errors, "restart_required": bool(added)})

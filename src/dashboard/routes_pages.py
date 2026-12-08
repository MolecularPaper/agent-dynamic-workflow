"""Read side of the dashboard's API: the page itself and the JSON its screens are drawn from (the overview of
all runs, one run, the organization, the model catalog).

Nothing here changes a run. Every answer is derived on request from the messenger transcript, git and the
runtime's health; ``data.py`` builds the views. The one thing kept between requests is the overview row of a
run whose ledger did not change since the last poll.
"""

from __future__ import annotations

import re
from typing import Any

from aiohttp import web

from src.clock import utc_now
from src.dashboard import data
from src.dashboard.context import DashboardContext
from src.dashboard.run_list import RunList
from src.domain.org import REGISTRY_PATH, OrgRegistry
from src.domain.seed import default_registry
from src.domain.work import USAGE_LIMIT_PAUSE
from src.gitops import naming
from src.resources import DASHBOARD_PAGE, packaged_text

_GIT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@^~-]{0,255}")  # never starts with '-': no git option injection


class PageRoutes:
    def __init__(self, context: DashboardContext, run_list: RunList):
        self._context = context
        self._run_list = run_list
        # overview rows by ledger size (message count, last id) and the provider the run waits for, if any
        self._summaries: dict[str, tuple[tuple[int, str, tuple[str, str] | None], dict[str, Any]]] = {}

    def reset(self) -> None:
        """Drop the overview rows cached from the previous runtime (another project or messenger)."""
        self._summaries.clear()

    async def index(self, request: web.Request) -> web.Response:
        html = packaged_text(DASHBOARD_PAGE)
        # Not framable: inside a foreign page's iframe the page's own /api/ calls are same-origin, so the
        # Sec-Fetch-Site guard would not see them and a single misdirected click could run an action.
        return web.Response(text=html, content_type="text/html", charset="utf-8",
                            headers={"Content-Security-Policy": "frame-ancestors 'none'",
                                     "X-Frame-Options": "DENY"})

    def _health(self) -> dict[str, Any]:
        return self._context.rt.health() if self._context.live else {"live": False}

    @staticmethod
    def _paused_providers(health: dict[str, Any]) -> dict[str, tuple[str, str]]:
        """run -> (provider, pause kind) it waits for (the first pause listing it), for runs with nothing else
        active."""
        paused = set(health.get("paused_runs", []))
        found: dict[str, tuple[str, str]] = {}
        for pause in health.get("pauses", []):
            for run in pause.get("runs", []):
                if run in paused:
                    found.setdefault(run, (pause["provider"], pause["kind"]))
        for run in paused:
            found.setdefault(run, ("", USAGE_LIMIT_PAUSE))
        return found

    async def overview(self, request: web.Request) -> web.Response:
        health = self._health()
        paused = self._paused_providers(health)
        runs = []
        for run in await self._run_list.run_ids():
            view = await self._context.rt.view(run)  # what this process holds; a run is fetched when opened
            # The ledger is append-only: the same message count and last id give the same summary, so a run
            # that did not change since the last poll (every finished one) is not rebuilt.
            until = (health.get("paused_until") or {}).get(run)
            # acks are not messages: a run whose last message was just processed changes state without growing
            key = (len(view.messages), view.messages[-1].message_id if view.messages else "", paused.get(run), until,
                   sum(1 for m in view.messages if m.acked))
            cached = self._summaries.get(run)
            if cached is None or cached[0] != key:
                provider, kind = paused.get(run, ("", USAGE_LIMIT_PAUSE))
                cached = (key, data.run_summary(run, view, paused_for_limit=run in paused,
                                                paused_provider=provider or None, paused_kind=kind,
                                                paused_until=until))
                self._summaries[run] = cached
            runs.append(cached[1])
        runs.sort(key=lambda r: r.get("started_at") or "", reverse=True)
        cfg = self._context.rt.cfg
        age = self._run_list.age()
        return web.json_response({
            "generated_at": utc_now(),
            "runs_age_seconds": round(age, 1),
            "project": cfg.project,
            "config": data.config_summary(cfg),
            "health": health,
            "runs": runs,
            "totals": {"runs": len(runs), "cost_usd": round(sum(r.get("cost_usd", 0) for r in runs), 6),
                       "in_progress": sum(1 for r in runs if r["state"] == data.STATE_IN_PROGRESS),
                       "waiting": sum(1 for r in runs if r["state"] in data.WAITING_STATES),
                       "finished": sum(1 for r in runs if r["state"] == data.STATE_FINISHED)},
        })

    async def run(self, request: web.Request) -> web.Response:
        run = await self._run_list.existing(request)
        view = await self._context.rt.loaded_view(run)
        git = self._context.rt.git
        with_worktree = set(await git.worktrees_snapshot())  # read-only: never waits for a checkout in progress
        branches = [{"branch": b, "worktree": b in with_worktree} for b in await git.list_branches(naming.run_prefix(run))]
        org = self._context.rt.org_of(run)
        if org is None and view.directive is not None:
            text = await git.read_file(naming.base_branch(run), REGISTRY_PATH) if branches else None
            org = OrgRegistry.from_yaml(text) if text else None
        health = self._health()
        paused = self._paused_providers(health)
        provider, kind = paused.get(run, ("", USAGE_LIMIT_PAUSE))
        return web.json_response(data.run_detail(run, view, branches=branches,
                                                 org_summary=org.summary() if org else None,
                                                 paused_for_limit=run in paused,
                                                 paused_provider=provider or None, paused_kind=kind,
                                                 paused_until=(health.get("paused_until") or {}).get(run)))

    async def org(self, request: web.Request) -> web.Response:
        ref = request.query.get("ref", "HEAD")
        if not _GIT_REF.fullmatch(ref):
            return web.json_response({"error": f"invalid git ref {ref!r}"}, status=400)
        text = await self._context.rt.git.read_file(ref, REGISTRY_PATH)
        org = OrgRegistry.from_yaml(text) if text else default_registry()
        return web.json_response({"ref": ref, "from_registry": text is not None,
                                 **data.org_tree(org, self._context.rt.catalog)})

    async def models(self, request: web.Request) -> web.Response:
        cfg = self._context.rt.cfg
        available = {n for n, p in cfg.models.providers.items() if p.available()}
        return web.json_response({"management_model": cfg.models.management_model, "strategy": cfg.models.strategy,
                                 "models": data.catalog_rows(self._context.rt.catalog, available)})

"""Read side of the dashboard's API: the page itself, the texts it shows, and the JSON its screens are drawn
from (the overview of all runs, one run, its messages, the dialog of a new run, the organization, the preview of
a Markdown text).

Nothing here changes a run. Every answer is derived on request from the messenger transcript, git and the
runtime's health; ``data.py`` builds the views. The one thing kept between requests is the overview row of a
run whose ledger did not change since the last poll. Whether a run is hidden is read from ``HiddenRuns`` and
added to the rows: it is the operator's choice on this machine, not a fact of the run.
"""

from __future__ import annotations

import re
from typing import Any

from aiohttp import web

from src.clock import utc_now
from src.dashboard import data
from src.dashboard.context import DashboardContext
from src.dashboard.hidden_runs import HiddenRuns
from src.dashboard.jsonapi import json_object, query_int
from src.dashboard.run_list import RunList
from src.domain.org import REGISTRY_PATH, OrgRegistry
from src.domain.seed import default_registry
from src.domain.work import USAGE_LIMIT_PAUSE
from src.gitops import naming
from src.i18n import catalog_text, t
from src.markdown import render_html
from src.resources import DASHBOARD_PAGE, packaged_text

_GIT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@^~-]{0,255}")  # never starts with '-': no git option injection
_PROJECT_REF = "HEAD"  # the revision the project's own organization is read from
# What an overview row is derived from: message count, last message id, the provider the run waits for and its
# pause kind (if any), the time the pause ends (if any), acknowledged messages.
_SummaryKey = tuple[int, str, tuple[str, str] | None, str | None, int]


def _totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The counts and the cost shown above a tab of the run list, over the rows of that tab."""
    return {"runs": len(rows), "cost_usd": round(sum(r.get("cost_usd", 0) for r in rows), 6),
            "in_progress": sum(1 for r in rows if r["state"] == data.STATE_IN_PROGRESS),
            "waiting": sum(1 for r in rows if r["state"] in data.WAITING_STATES),
            "finished": sum(1 for r in rows if r["state"] == data.STATE_FINISHED)}


class PageRoutes:
    def __init__(self, context: DashboardContext, run_list: RunList, hidden: HiddenRuns):
        self._context = context
        self._run_list = run_list
        self._hidden = hidden
        self._summaries: dict[str, tuple[_SummaryKey, dict[str, Any]]] = {}  # overview rows, rebuilt when the key changes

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

    async def texts(self, request: web.Request) -> web.Response:
        """The texts of one language as the page reads them: the catalog file itself. Never taken from a cache,
        so that the page of a newer program does not show the texts of the one it replaced."""
        try:
            text = catalog_text(request.match_info["language"])
        except KeyError:
            raise web.HTTPNotFound from None
        return web.Response(text=text, content_type="application/json", charset="utf-8",
                            headers={"Cache-Control": "no-cache"})

    async def markdown(self, request: web.Request) -> web.Response:
        """The HTML of a Markdown text the operator is writing: the preview tab of an input box. A POST only
        because the text is too long for a query string; nothing is stored."""
        text = (await json_object(request)).get("text", "")
        if not isinstance(text, str):
            return web.json_response({"error": t("errors.api.preview_text")}, status=400)
        return web.json_response({"html": render_html(text)})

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
        listed = await self._run_list.run_ids()
        hidden = self._hidden.ids()
        for gone in self._summaries.keys() - set(listed):  # deleted here or on another machine
            del self._summaries[gone]
        for run in listed:
            view = await self._context.rt.view(run)  # what this process holds; a run is fetched when opened
            # The ledger is append-only: the same message count and last id give the same summary, so a run
            # that did not change since the last poll (every finished one) is not rebuilt.
            until = (health.get("paused_until") or {}).get(run)
            # acks are not messages: a run whose last message was just processed changes state without growing
            key: _SummaryKey = (len(view.messages), view.messages[-1].message_id if view.messages else "",
                                paused.get(run), until, sum(1 for m in view.messages if m.acked))
            cached = self._summaries.get(run)
            if cached is None or cached[0] != key:
                provider, kind = paused.get(run, ("", USAGE_LIMIT_PAUSE))
                cached = (key, data.run_summary(run, view, paused_for_limit=run in paused,
                                                paused_provider=provider or None, paused_kind=kind,
                                                paused_until=until))
                self._summaries[run] = cached
            runs.append({**cached[1], "hidden": run in hidden})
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
            "totals": _totals([r for r in runs if not r["hidden"]]),
            "hidden_totals": _totals([r for r in runs if r["hidden"]]),
        })

    async def run(self, request: web.Request) -> web.Response:
        limit = min(query_int(request, "message_limit", data.MESSAGE_LIMIT, minimum=0), data.MESSAGE_LIMIT)
        run = await self._run_list.existing(request)
        view = await self._context.rt.loaded_view(run)
        git = self._context.rt.git
        with_worktree = set(await git.worktrees_snapshot())  # read-only: never waits for a checkout in progress
        branches = [{"branch": b, "worktree": b in with_worktree} for b in await git.list_branches(naming.run_prefix(run))]
        org = await self._run_org(run) if view.directive is not None else None
        health = self._health()
        paused = self._paused_providers(health)
        provider, kind = paused.get(run, ("", USAGE_LIMIT_PAUSE))
        detail = data.run_detail(run, view, branches=branches, org_summary=org.summary() if org else None,
                                 paused_for_limit=run in paused, paused_provider=provider or None, paused_kind=kind,
                                 paused_until=(health.get("paused_until") or {}).get(run), message_limit=limit)
        return web.json_response({**detail, "hidden": run in self._hidden.ids()})

    async def messages(self, request: web.Request) -> web.Response:
        """One page of a run's messages, narrowed by ``type`` and ``search``."""
        page = query_int(request, "page", 1, minimum=1)
        size = min(query_int(request, "size", data.MESSAGE_PAGE_SIZE, minimum=1), data.MESSAGE_PAGE_MAX)
        view = await self._context.rt.loaded_view(await self._run_list.existing(request))
        return web.json_response(data.message_page(view, page=page, size=size, kind=request.query.get("type", ""),
                                                   text=request.query.get("search", "")))

    async def new_run(self, request: web.Request) -> web.Response:
        """The branches a new run can start from and, for a repository without a commit, the problem that keeps
        a run from starting."""
        git = self._context.rt.git
        has_commits = await git.has_commits()
        branches = await git.list_branches("") if has_commits else []
        return web.json_response(data.new_run(branches, await git.current_branch(), has_commits=has_commits))

    async def _run_org(self, run: str) -> OrgRegistry | None:
        """The organization ``run`` works with: the one this process holds, else the registry on its run branch.
        None while there is neither (the branch is not created yet, or is on another machine)."""
        org = self._context.rt.org_of(run)
        if org is None:
            text = await self._context.rt.git.read_file(naming.base_branch(run), REGISTRY_PATH)
            org = OrgRegistry.from_yaml(text) if text else None
        return org

    async def org(self, request: web.Request) -> web.Response:
        """The organization at ``ref`` (the project's HEAD unless given) or, with ``run``, the one of that run,
        whose changes reach HEAD only when its branch is merged. A run without a registry of its own is answered
        with the one at ``ref``."""
        ref, run = request.query.get("ref", _PROJECT_REF), request.query.get("run")
        if not _GIT_REF.fullmatch(ref):
            return web.json_response({"error": t("errors.api.bad_git_ref")}, status=400)
        if run is not None:
            org = await self._run_org(await self._run_list.require(run))
            if org is not None:
                return web.json_response({"run": run, "ref": naming.base_branch(run), "from_registry": True,
                                         **data.org_tree(org, self._context.rt.catalog)})
        text = await self._context.rt.git.read_file(ref, REGISTRY_PATH)
        org = OrgRegistry.from_yaml(text) if text else default_registry()
        return web.json_response({"run": run, "ref": ref, "from_registry": text is not None,
                                 **data.org_tree(org, self._context.rt.catalog)})

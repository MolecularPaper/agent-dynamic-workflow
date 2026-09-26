"""HTTP server of the admin dashboard (aiohttp, which discord.py already depends on).

Endpoints: ``/`` (the page), ``/api/overview``, ``/api/runs/{run}``, ``/api/org``, ``/api/models``, and
the actions ``POST /api/runs`` (start), ``/api/runs/{run}/answer|cancel|resume``. Actions go through the
same ``Runtime`` methods as the slash commands, so they are messenger posts like everything else.

There is no authentication: the server binds to the loopback address by default and refuses
requests whose ``Host`` is not the address it serves (DNS rebinding); actions require a JSON body,
which browsers only send cross-origin after a CORS preflight that this server never answers.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from importlib import resources
from typing import Any

from aiohttp import web

from adw.dashboard import data
from adw.domain.org import REGISTRY_PATH, OrgRegistry
from adw.domain.seed import default_registry
from adw.gitops.service import GitError

log = logging.getLogger(__name__)
LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


class DashboardServer:
    def __init__(self, runtime, *, host: str = "127.0.0.1", port: int = 8765, live: bool = True):
        """``live``: the runtime's handlers run in this process (``adw serve``); otherwise the dashboard
        only observes the messenger and git, and ``resume`` is not available."""
        self.rt = runtime
        self.host, self.port, self.live = host, port, live
        self.url: str | None = None
        self._runner: web.AppRunner | None = None
        self.app = web.Application(middlewares=[self._guard])
        self.app.add_routes([
            web.get("/", self.index),
            web.get("/api/overview", self.overview),
            web.get("/api/runs/{run}", self.run),
            web.get("/api/org", self.org),
            web.get("/api/models", self.models),
            web.post("/api/runs", self.start_run),
            web.post("/api/runs/{run}/answer", self.answer),
            web.post("/api/runs/{run}/cancel", self.cancel),
            web.post("/api/runs/{run}/resume", self.resume),
        ])

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> str:
        if self.host not in LOOPBACK:
            log.warning("dashboard on %s is reachable from the network and has no authentication", self.host)
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        host, port = self._runner.addresses[0][:2]
        self.port = port
        self.url = f"http://{'[' + host + ']' if ':' in host else host}:{port}/"
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------------ guard
    @web.middleware
    async def _guard(self, request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
        hostname = request.url.host or ""
        if hostname not in LOOPBACK and hostname != self.host:
            return web.json_response({"error": f"unexpected Host {request.host!r}"}, status=421)
        if request.method == "POST" and request.content_type != "application/json":
            return web.json_response({"error": "actions need a JSON body (Content-Type: application/json)"},
                                     status=415)
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except (GitError, ValueError, KeyError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:  # noqa: BLE001 - the page shows the error instead of a blank panel
            log.exception("dashboard request %s failed", request.path)
            return web.json_response({"error": f"{type(exc).__name__}: {exc}"}, status=500)

    # ------------------------------------------------------------------ pages
    async def index(self, request: web.Request) -> web.Response:
        html = resources.files("adw.resources").joinpath("dashboard.html").read_text(encoding="utf-8")
        return web.Response(text=html, content_type="text/html", charset="utf-8")

    def _health(self) -> dict[str, Any]:
        return self.rt.health() if self.live else {"live": False}

    async def overview(self, request: web.Request) -> web.Response:
        health = self._health()
        paused = set(health.get("paused_runs", []))
        runs = []
        for run in await self.rt.messenger.list_runs():
            view = await self.rt.view(run)  # what this process holds; a run is fetched when opened
            runs.append(data.run_summary(run, view, paused_for_limit=run in paused))
        runs.sort(key=lambda r: r.get("started_at") or "", reverse=True)
        cfg = self.rt.cfg
        return web.json_response({
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "project": cfg.project,
            "config": data.config_summary(cfg),
            "health": health,
            "runs": runs,
            "totals": {"runs": len(runs), "cost_usd": round(sum(r.get("cost_usd", 0) for r in runs), 6),
                       "in_progress": sum(1 for r in runs if r["state"] == "in_progress"),
                       "waiting": sum(1 for r in runs if r["state"].startswith(("waiting", "paused"))),
                       "finished": sum(1 for r in runs if r["state"] == "finished")},
        })

    async def run(self, request: web.Request) -> web.Response:
        run = request.match_info["run"]
        view = await self.rt.loaded_view(run)
        git = self.rt.git
        worktrees = await git.out("worktree", "list", "--porcelain")
        with_worktree = {line[len("branch refs/heads/"):] for line in worktrees.splitlines()
                         if line.startswith("branch refs/heads/")}
        branches = [{"branch": b, "worktree": b in with_worktree} for b in await git.list_branches(f"adw/{run}/")]
        org = self.rt.org_of(run)
        if org is None and view.directive is not None:
            text = await git.read_file(f"adw/{run}/_base", REGISTRY_PATH) if branches else None
            org = OrgRegistry.from_yaml(text) if text else None
        paused = run in set(self._health().get("paused_runs", []))
        return web.json_response(data.run_detail(run, view, branches=branches,
                                                 org_summary=org.summary() if org else None,
                                                 paused_for_limit=paused))

    async def org(self, request: web.Request) -> web.Response:
        ref = request.query.get("ref", "HEAD")
        text = await self.rt.git.read_file(ref, REGISTRY_PATH)
        org = OrgRegistry.from_yaml(text) if text else default_registry()
        return web.json_response({"ref": ref, "from_registry": text is not None,
                                 **data.org_tree(org, self.rt.catalog)})

    async def models(self, request: web.Request) -> web.Response:
        cfg = self.rt.cfg
        available = {n for n, p in cfg.models.providers.items() if p.available()}
        return web.json_response({"management_model": cfg.models.management_model, "strategy": cfg.models.strategy,
                                 "models": data.catalog_rows(self.rt.catalog, available)})

    # ------------------------------------------------------------------ actions
    async def start_run(self, request: web.Request) -> web.Response:
        body = await request.json()
        instruction = str(body.get("instruction", "")).strip()
        base = str(body.get("base_branch", "main")).strip() or "main"
        if not instruction:
            return web.json_response({"error": "instruction is required"}, status=400)
        run = await self.rt.start_run(base, instruction, "dashboard")
        return web.json_response({"run": run, "result": f"run `{run}` started on base `{base}`"})

    async def answer(self, request: web.Request) -> web.Response:
        body = await request.json()
        text = str(body.get("text", "")).strip()
        if not text:
            return web.json_response({"error": "text is required"}, status=400)
        budget = body.get("budget_usd")
        result = await self.rt.answer(request.match_info["run"], text, float(budget) if budget else None)
        return web.json_response({"result": result})

    async def cancel(self, request: web.Request) -> web.Response:
        return web.json_response({"result": await self.rt.cancel(request.match_info["run"])})

    async def resume(self, request: web.Request) -> web.Response:
        if not self.live:
            return web.json_response({"error": "resume needs the process that runs the agents: use "
                                               "/adw resume in Discord while `adw serve` runs, or `adw resume`"},
                                     status=409)
        return web.json_response({"result": await self.rt.resume_command(request.match_info["run"])})

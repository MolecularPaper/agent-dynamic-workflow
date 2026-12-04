"""HTTP server of the admin dashboard (aiohttp, which discord.py already depends on).

Endpoints: ``/`` (the page), ``/api/overview``, ``/api/runs/{run}``, ``/api/org``, ``/api/models``, and
the actions ``POST /api/runs`` (start), ``/api/runs/{run}/answer|cancel|resume``. Actions go through the
same ``Runtime`` methods as the slash commands, so they are messenger posts like everything else.
``/api/settings`` reads and writes ``.adw/config.yaml`` and ``/api/secrets`` the secret store (status
only, never values); ``/api/app/*`` is the desktop application's panel (project, runtime start/stop).
The server can run without a runtime (the desktop app before a project is configured): the endpoints
above that need one answer 409 until ``attach()`` is called.

There is no authentication: the server binds to the loopback address by default and refuses
requests whose ``Host`` is neither a loopback name, the bind address nor one of
``dashboard.allowed_hosts`` (DNS rebinding); a wildcard bind (0.0.0.0, ::) therefore needs
``allowed_hosts``. Actions require a JSON body, which browsers only send cross-origin after a CORS
preflight that this server never answers. Reads have a side effect too (the first request for a run
this process has not loaded fetches its history), so every ``/api/`` request a browser marks as coming
from another site (``Sec-Fetch-Site: cross-site`` or ``same-site``, which a ``no-cors`` GET carries even
though it has no ``Origin`` header) is refused with 403; the page's own requests are ``same-origin`` and
non-browser clients send no such header.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import yaml
from aiohttp import web
from yarl import URL

from adw.clock import utc_now
from adw.config import (
    CONFIG_PATH,
    DASHBOARD_HOST,
    DASHBOARD_PORT,
    DASHBOARD_TOKEN_ENV,
    LOOPBACK_HOSTS,
    AdwConfig,
    unknown_keys,
)
from adw.dashboard import data
from adw.dashboard.context import DashboardContext
from adw.dashboard.settings import ConfigInvalid, config_json, form_sections, save_config, unvalidated_config
from adw.domain.envelope import SAFE_RUN_ID
from adw.domain.org import REGISTRY_PATH, OrgRegistry
from adw.domain.seed import default_registry
from adw.domain.work import USAGE_LIMIT_PAUSE
from adw.errors import SetupError
from adw.gitops import naming
from adw.gitops.service import GitError
from adw.resources import DASHBOARD_PAGE, packaged_text
from adw.secrets import SecretStore, secret_names

log = logging.getLogger(__name__)
WILDCARD = frozenset({"", "0.0.0.0", "::", "[::]"})
SAME_SITE = frozenset({"", "same-origin", "none"})  # Sec-Fetch-Site values of the page's own requests and of curl
GIT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@^~-]{0,255}")  # never starts with '-': no git option injection


def host_of(entry: str) -> str | None:
    """The host name of an ``allowed_hosts`` entry, as ``request.url.host`` reports it: lowercase, without
    scheme, port, path or IPv6 brackets. ``192.168.1.5:8765``, ``http://adw.example/`` and ``[::1]:8765``
    are accepted; anything without a host is ``None``."""
    text = entry.strip()
    candidates = [text if "://" in text else f"//{text}"]
    if "://" not in text and text.count(":") > 1 and not text.startswith("["):
        candidates.append(f"//[{text}]")  # a bare IPv6 address, as `ip addr` prints it and dashboard.host takes it
    for candidate in candidates:
        try:
            url = URL(candidate)
        except ValueError:
            continue
        if url.host:
            return url.host.lower()
    return None


NEEDS_RUNTIME = ("/api/overview", "/api/runs", "/api/org", "/api/models")


async def _json_object(request: web.Request) -> dict[str, Any]:
    """The request body as a JSON object; anything else (an array, a string, invalid JSON) is a 400, not a 500
    with a Python exception name shown on the page."""
    try:
        body = await request.json()
    except ValueError as exc:
        raise web.HTTPBadRequest(text=json.dumps({"error": f"invalid JSON body: {exc}"}),
                                 content_type="application/json") from exc
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text='{"error": "the JSON body must be an object"}', content_type="application/json")
    return body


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
        # The run list comes from messenger.list_runs(), a REST scan of the runs forum on Discord: the page
        # polls every few seconds, so the list is cached and refreshed at most once per runs_min_refresh.
        self.runs_ttl, self.runs_min_refresh = 30.0, 5.0
        self._runs: list[str] = []
        self._runs_at: float | None = None
        self._runs_lock = asyncio.Lock()
        self._started_here: set[str] = set()  # runs this dashboard started: listed even before a scan sees them
        # overview rows by ledger size (message count, last id) and the provider the run waits for, if any
        self._summaries: dict[str, tuple[tuple[int, str, tuple[str, str] | None], dict[str, Any]]] = {}
        self._runner: web.AppRunner | None = None
        self.app = web.Application(middlewares=[self._guard])
        self.app.add_routes([
            web.get("/", self.index),
            web.get("/api/overview", self.overview),
            web.get("/api/runs/{run}", self.run),
            web.get("/api/org", self.org),
            web.get("/api/models", self.models),
            web.post("/api/runs", self.start_run),
            web.post("/api/runs/refresh", self.refresh_runs),
            web.post("/api/runs/{run}/answer", self.answer),
            web.post("/api/runs/{run}/cancel", self.cancel),
            web.post("/api/runs/{run}/resume", self.resume),
            web.post("/api/runs/{run}/redeliver", self.redeliver),
            web.get("/api/settings", self.settings),
            web.post("/api/settings", self.save_settings),
            web.get("/api/secrets", self.secrets_status),
            web.post("/api/secrets", self.save_secret),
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
        self._runs, self._runs_at, self._started_here = [], None, set()
        self._summaries.clear()  # rows cached from a previous runtime (another project or messenger)

    def detach(self) -> None:
        self.rt = None
        self._runs, self._runs_at, self._started_here = [], None, set()
        self._summaries.clear()

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> str:
        if self._bad_hosts:
            raise SetupError(f"dashboard.allowed_hosts entries without a host name: {self._bad_hosts}")
        if self.host in WILDCARD and not self.allowed_hosts:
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
        shown = self.allowed_hosts[0] if self.host in WILDCARD else host  # both without brackets or port
        self.url = f"http://{'[' + shown + ']' if ':' in shown else shown}:{port}/"
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------------ guard
    @web.middleware
    async def _guard(self, request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
        hostname = (request.url.host or "").lower()
        if hostname not in LOOPBACK_HOSTS and hostname != self.host and hostname not in self.allowed_hosts:
            return web.json_response({"error": f"unexpected Host {request.host!r}: add {hostname!r} to "
                                               "dashboard.allowed_hosts"}, status=421)
        site = request.headers.get("Sec-Fetch-Site", "").lower()
        if request.path.startswith("/api/") and site not in SAME_SITE:
            return web.json_response({"error": f"cross-site request refused (Sec-Fetch-Site: {site})"}, status=403)
        if request.method == "POST" and request.content_type != "application/json":
            return web.json_response({"error": "actions need a JSON body (Content-Type: application/json)"},
                                     status=415)
        if request.method == "POST" and (denied := self._network_action_denied(request)) is not None:
            return denied
        if self.rt is None and request.path.startswith(NEEDS_RUNTIME):
            return web.json_response({"error": "the runtime is not running: choose a project and start it in the "
                                               "app panel", "runtime_stopped": True}, status=409)
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except ConfigInvalid as exc:
            return web.json_response({"error": str(exc), "errors": exc.errors}, status=400)
        except (GitError, ValueError, KeyError, SetupError) as exc:
            # Mostly a request that asked for what does not exist. It is also what a read of the run data raises
            # when it fails: the test host's check got such an answer once and nothing said what had failed.
            log.warning("dashboard request %s %s answered 400 (%s): %s", request.method, request.path, type(exc).__name__, exc)
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:  # noqa: BLE001 - the page shows the error instead of a blank panel
            log.exception("dashboard request %s failed", request.path)
            return web.json_response({"error": f"{type(exc).__name__}: {exc}"}, status=500)

    def _network_action_denied(self, request: web.Request) -> web.Response | None:
        """On a dashboard bound to the network (no authentication otherwise) every action needs the token of
        ``dashboard.token_env`` in ``X-ADW-Token``; without the variable the dashboard is read-only there. Runs
        cost money (each may spend ``budget_usd``), ``answer`` can raise a budget and ``cancel`` stops work, so
        an unauthenticated network client must not reach them. The loopback address and the desktop app are
        the operator's own machine and need nothing."""
        if self.host in LOOPBACK_HOSTS:
            return None
        expected = os.environ.get(self.token_env, "")
        if not expected:
            return web.json_response({"error": f"actions are read-only on a dashboard reachable from the network: set "
                                               f"{self.token_env} on the host and send its value in X-ADW-Token, or "
                                               "use the messenger", "token_required": True}, status=403)
        given = request.headers.get("X-ADW-Token", "")
        if not hmac.compare_digest(given.encode(), expected.encode()):
            return web.json_response({"error": "X-ADW-Token is missing or wrong", "token_required": True}, status=403)
        return None

    # ------------------------------------------------------------------ run list
    async def run_ids(self, force: bool = False) -> list[str]:
        async with self._runs_lock:
            age = None if self._runs_at is None else time.monotonic() - self._runs_at
            if age is not None and (age < self.runs_min_refresh or (not force and age < self.runs_ttl)):
                return self._runs
            scanned = set(await self.rt.messenger.list_runs())
            self._started_here -= scanned  # a run the messenger lists no longer needs the local memory
            self._runs = sorted(scanned | self._started_here)
            self._runs_at = time.monotonic()
            return self._runs

    def _remember_run(self, run: str) -> None:
        """A scan that was already in flight read the messenger before this run existed; keeping the id
        aside makes the union above list the run whichever finishes first."""
        self._started_here.add(run)
        if run not in self._runs:
            self._runs = sorted([*self._runs, run])

    async def _known_run(self, run: str) -> bool:
        """Only runs that exist are looked up: fetching an unknown run's history scans the whole guild."""
        if not SAFE_RUN_ID.fullmatch(run):
            raise web.HTTPBadRequest(text='{"error": "invalid run id"}', content_type="application/json")
        # No forced rescan for an unknown id: a GET must not be able to drive messenger scans. A run
        # started on Discord since the last scan appears with the next refresh (TTL or the refresh action).
        return run in await self.run_ids() or (await self.rt.view(run)).directive is not None

    async def _existing(self, request: web.Request) -> str:
        run = request.match_info["run"]
        if not await self._known_run(run):
            raise web.HTTPNotFound(text=f'{{"error": "unknown run {run}"}}', content_type="application/json")
        return run

    # ------------------------------------------------------------------ pages
    async def index(self, request: web.Request) -> web.Response:
        html = packaged_text(DASHBOARD_PAGE)
        # Not framable: inside a foreign page's iframe the page's own /api/ calls are same-origin, so the
        # Sec-Fetch-Site guard would not see them and a single misdirected click could run an action.
        return web.Response(text=html, content_type="text/html", charset="utf-8",
                            headers={"Content-Security-Policy": "frame-ancestors 'none'",
                                     "X-Frame-Options": "DENY"})

    def _health(self) -> dict[str, Any]:
        return self.rt.health() if self.live else {"live": False}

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
        for run in await self.run_ids():
            view = await self.rt.view(run)  # what this process holds; a run is fetched when opened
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
        cfg = self.rt.cfg
        age = 0.0 if self._runs_at is None else time.monotonic() - self._runs_at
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
        run = await self._existing(request)
        view = await self.rt.loaded_view(run)
        git = self.rt.git
        with_worktree = set(await git.worktrees_snapshot())  # read-only: never waits for a checkout in progress
        branches = [{"branch": b, "worktree": b in with_worktree} for b in await git.list_branches(naming.run_prefix(run))]
        org = self.rt.org_of(run)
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
        if not GIT_REF.fullmatch(ref):
            return web.json_response({"error": f"invalid git ref {ref!r}"}, status=400)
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
    async def refresh_runs(self, request: web.Request) -> web.Response:
        """Rescan the messenger for runs now (an action, so a foreign page cannot trigger it with a GET)."""
        runs = await self.run_ids(force=True)
        return web.json_response({"result": f"{len(runs)} runs listed", "runs": runs})

    async def start_run(self, request: web.Request) -> web.Response:
        body = await _json_object(request)
        instruction = str(body.get("instruction", "")).strip()
        base = str(body.get("base_branch", "main")).strip() or "main"
        if not instruction:
            return web.json_response({"error": "instruction is required"}, status=400)
        run = await self.rt.start_run(base, instruction, "dashboard")
        self._remember_run(run)
        return web.json_response({"run": run, "result": f"run `{run}` started on base `{base}`"})

    async def answer(self, request: web.Request) -> web.Response:
        body = await _json_object(request)
        text = str(body.get("text", "")).strip()
        if not text:
            return web.json_response({"error": "text is required"}, status=400)
        budget = body.get("budget_usd")
        run = await self._existing(request)
        # The form was drawn from an earlier poll. If the question has been answered meanwhile (e.g. on
        # Discord) the answer would be dropped silently, and if another question opened since, it would
        # be recorded against that one: refuse both and keep the operator's draft.
        questions = data.open_questions(await self.rt.loaded_view(run))
        if not questions:
            return web.json_response({"error": f"run {run} has no open question (answered elsewhere?)"}, status=409)
        asked = body.get("question_id")
        if asked and asked != questions[-1].id:
            return web.json_response({"error": f"question {asked} is no longer the open question of run {run} "
                                               "(answered elsewhere, and another question is open now)"}, status=409)
        return web.json_response({"result": await self.rt.answer(run, text, float(budget) if budget else None)})

    async def cancel(self, request: web.Request) -> web.Response:
        return web.json_response({"result": await self.rt.cancel(await self._existing(request))})

    async def resume(self, request: web.Request) -> web.Response:
        if not self.live:
            return web.json_response({"error": "resume needs the process that runs the agents: use "
                                               "/adw resume in Discord while `adw serve` runs, or `adw resume`"},
                                     status=409)
        # {"lift_usage_limit": true}: the operator knows that the plan's limit is gone before the time the provider
        # gave; without it a usage-limit pause stays (its reset time is the provider's)
        body = await _json_object(request) if request.can_read_body else {}
        return web.json_response({"result": await self.rt.resume_command(
            await self._existing(request), lift_limit=body.get("lift_usage_limit") is True)})

    async def redeliver(self, request: web.Request) -> web.Response:
        """Give the run's undeliverable messages (or the one named by ``message_id``) a new set of attempts."""
        if not self.live:
            return web.json_response({"error": "redelivery needs the process that runs the agents (`adw serve`)"},
                                     status=409)
        body = await _json_object(request) if request.can_read_body else {}
        message_id = str(body.get("message_id") or "").strip() or None
        return web.json_response({"result": await self.rt.redeliver_command(await self._existing(request), message_id)})

    # ------------------------------------------------------------------ settings and secrets
    def _root(self) -> Path:
        if self.project_root is None:
            raise web.HTTPConflict(text='{"error": "no project is open"}', content_type="application/json")
        return self.project_root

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
        return self.rt is not None

    def _writable(self) -> None:
        """Writing the configuration and the secrets is for the desktop application and a dashboard on the
        loopback address only. A dashboard exposed to the network (0.0.0.0 + allowed_hosts) has no
        authentication, and the configuration is what bounds Worker commands, the sandbox and the final
        checks: rewriting it from the network would turn every run into command execution on the host, so not
        even the action token (``_network_action_denied``) opens it."""
        if self.host not in LOOPBACK_HOSTS:  # the desktop app always binds the loopback address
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
        body = await _json_object(request)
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
            rows, problems, error = self.secrets.status(cfg), self.secrets.problems(), None
        except SetupError as exc:
            rows, problems, error = [], [], str(exc)
        return web.json_response({"path": str(self.secrets.path), "secrets": rows, "problems": problems,
                                 "error": error, "restart_required": self._restart_required()})

    async def save_secret(self, request: web.Request) -> web.Response:
        self._writable()
        body = await _json_object(request)
        if body.get("reset"):  # the file cannot be read: move it aside so the store is usable again
            aside = self.secrets.discard_broken()
            if self.controller is not None:
                self.controller.export_secrets()
            return web.json_response({"result": f"moved the unreadable file to {aside}" if aside else
                                      "the file is readable; nothing was moved",
                                      "secrets": self.secrets.status(self._config_or_defaults()),
                                      "restart_required": self._restart_required()})
        name = str(body.get("name", ""))
        allowed = secret_names(self._config_or_defaults())
        if name not in allowed:
            return web.json_response({"error": f"{name!r} is not a variable the configuration refers to "
                                               f"(allowed: {sorted(allowed)})"}, status=400)
        if body.get("delete"):
            if not self.secrets.delete(name):
                return web.json_response({"error": f"{name} is not stored here (set in the environment of this "
                                                   "process, or not at all)"}, status=409)
            result = f"{name} removed"
        else:
            self.secrets.set(name, str(body.get("value", "")))
            result = f"{name} saved"
        return web.json_response({"result": result, "secrets": self.secrets.status(self._config_or_defaults()),
                                 "restart_required": self._restart_required()})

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
        body = await _json_object(request)
        status = await self._controller().open_project(str(body.get("path", "")))
        return web.json_response({"result": f"project {status['project']} opened"
                                            + (f" (created {', '.join(status['created'])})" if status["created"] else ""),
                                 **status})

    async def app_start(self, request: web.Request) -> web.Response:
        body = await _json_object(request)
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

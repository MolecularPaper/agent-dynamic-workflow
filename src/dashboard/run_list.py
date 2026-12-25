"""The runs a request to the dashboard may name: the ids the messenger lists, cached between the page's polls,
and the lookup that refuses an id that is not a run.

The list comes from ``messenger.list_runs()``, a REST scan of the runs forum on Discord. The page polls every
few seconds, so the list is kept for ``runs_ttl`` seconds and a forced rescan is honoured at most once per
``runs_min_refresh`` seconds.
"""

from __future__ import annotations

import asyncio
import time

from aiohttp import web

from src.dashboard.context import DashboardContext
from src.dashboard.jsonapi import error_text
from src.domain.envelope import SAFE_RUN_ID
from src.i18n import t

_RUNS_TTL = 30.0  # seconds a scanned list is served before a poll rescans the messenger
_RUNS_MIN_REFRESH = 5.0  # seconds within which not even the refresh action rescans


class RunList:
    def __init__(self, context: DashboardContext):
        self._context = context
        self.runs_ttl, self.runs_min_refresh = _RUNS_TTL, _RUNS_MIN_REFRESH
        self._runs: list[str] = []
        self._runs_at: float | None = None  # time.monotonic() of the last scan
        self._runs_lock = asyncio.Lock()
        self._started_here: set[str] = set()  # runs this dashboard started: listed even before a scan sees them
        self._deleted_here: set[str] = set()  # runs this dashboard deleted: unlisted even while a scan names them

    def reset(self) -> None:
        """Forget the list of the previous runtime (another project or messenger)."""
        self._runs, self._runs_at, self._started_here, self._deleted_here = [], None, set(), set()

    def age(self) -> float:
        """Seconds since the messenger was last scanned; 0.0 before the first scan."""
        return 0.0 if self._runs_at is None else time.monotonic() - self._runs_at

    async def run_ids(self, force: bool = False) -> list[str]:
        """The ids of the runs: the cached list while it is young enough, otherwise a new scan of the messenger.
        ``force`` asks for a scan before ``runs_ttl`` has passed."""
        async with self._runs_lock:
            age = None if self._runs_at is None else time.monotonic() - self._runs_at
            if age is not None and (age < self.runs_min_refresh or (not force and age < self.runs_ttl)):
                return self._runs
            scanned = set(await self._context.rt.messenger.list_runs())
            self._started_here -= scanned  # a run the messenger lists no longer needs the local memory
            self._deleted_here &= scanned  # nor does a deleted run the messenger has stopped listing
            self._runs = sorted((scanned | self._started_here) - self._deleted_here)
            self._runs_at = time.monotonic()
            return self._runs

    def remember_run(self, run: str) -> None:
        """A scan that was already in flight read the messenger before this run existed; keeping the id
        aside makes the union above list the run whichever finishes first."""
        self._started_here.add(run)
        if run not in self._runs:
            self._runs = sorted([*self._runs, run])

    def forget_run(self, run: str) -> None:
        """``run`` was deleted. A scan that was already in flight read the messenger while the run existed
        (and Discord's thread list names a deleted post until its gateway event arrives): keeping the id aside
        keeps the run out of the list whichever finishes first."""
        self._started_here.discard(run)
        self._deleted_here.add(run)
        self._runs = [listed for listed in self._runs if listed != run]

    async def _known_run(self, run: str) -> bool:
        """Only runs that exist are looked up: fetching an unknown run's history scans the whole guild."""
        if not SAFE_RUN_ID.fullmatch(run):
            raise web.HTTPBadRequest(text=error_text(t("errors.api.bad_run_id")), content_type="application/json")
        # No forced rescan for an unknown id: a GET must not be able to drive messenger scans. A run
        # started on Discord since the last scan appears with the next refresh (TTL or the refresh action).
        return run in await self.run_ids() or (await self._context.rt.view(run)).directive is not None

    async def require(self, run: str) -> str:
        """``run`` when a request may name it: 400 for a malformed id, 404 for an id that is not a run."""
        if not await self._known_run(run):
            raise web.HTTPNotFound(text=error_text(t("errors.api.unknown_run", run=run)),
                                   content_type="application/json")
        return run

    async def existing(self, request: web.Request) -> str:
        """The run named in the request's path, refused as ``require`` refuses it."""
        return await self.require(request.match_info["run"])

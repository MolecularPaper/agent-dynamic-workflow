"""Actions on runs: start, answer, cancel, resume and redeliver, the rescan of the run list, and the
management of the list (hide, unhide, delete).

The first group calls the same ``Runtime`` methods as the slash commands, so each one is a messenger post like
everything else. ``resume``, ``redeliver`` and ``delete`` need the process that runs the agents and answer 409 on
a dashboard that only observes. ``hide`` and ``unhide`` change the list of this machine only (``HiddenRuns``)
and work in both modes.
"""

from __future__ import annotations

import logging

from aiohttp import web

from src.dashboard import data
from src.dashboard.context import DashboardContext
from src.dashboard.hidden_runs import HiddenRuns
from src.dashboard.jsonapi import json_object
from src.dashboard.run_list import RunList
from src.errors import RunDeletionRefused
from src.explain import explain_read_failure
from src.i18n import t

log = logging.getLogger(__name__)


class ActionRoutes:
    def __init__(self, context: DashboardContext, run_list: RunList, hidden: HiddenRuns):
        self._context = context
        self._run_list = run_list
        self._hidden = hidden

    async def refresh_runs(self, request: web.Request) -> web.Response:
        """Rescan the messenger for runs now (an action, so a foreign page cannot trigger it with a GET)."""
        runs = await self._run_list.run_ids(force=True)
        return web.json_response({"result": t("results.runs_listed", count=len(runs)), "runs": runs})

    async def start_run(self, request: web.Request) -> web.Response:
        body = await json_object(request)
        instruction = str(body.get("instruction", "")).strip()
        base = str(body.get("base_branch", "main")).strip() or "main"
        if not instruction:
            return web.json_response({"error": t("errors.api.instruction_empty")}, status=400)
        run = await self._context.rt.start_run(base, instruction, "dashboard")
        self._run_list.remember_run(run)
        return web.json_response({"run": run, "result": t("commands.started", run=run, base=base)})

    async def answer(self, request: web.Request) -> web.Response:
        body = await json_object(request)
        text = str(body.get("text", "")).strip()
        if not text:
            return web.json_response({"error": t("errors.api.answer_empty")}, status=400)
        asked_budget = body.get("budget_usd")
        try:
            budget = float(asked_budget) if asked_budget else None
        except (TypeError, ValueError):  # a list or a word: refused here, before the run is read
            return web.json_response({"error": t("errors.api.budget_not_number")}, status=400)
        run = await self._run_list.existing(request)
        # The form was drawn from an earlier poll. If the question has been answered meanwhile (e.g. on
        # Discord) the answer would be dropped silently, and if another question opened since, it would
        # be recorded against that one: refuse both and keep the operator's draft.
        questions = data.open_questions(await self._context.rt.loaded_view(run))
        if not questions:
            return web.json_response({"error": t("errors.api.no_open_question", run=run)}, status=409)
        asked = body.get("question_id")
        if asked and asked != questions[-1].id:
            return web.json_response({"error": t("errors.api.question_changed", run=run)}, status=409)
        return web.json_response({"result": await self._context.rt.answer(run, text, budget)})

    async def cancel(self, request: web.Request) -> web.Response:
        return web.json_response({"result": await self._context.rt.cancel(await self._run_list.existing(request))})

    async def resume(self, request: web.Request) -> web.Response:
        if not self._context.live:
            return web.json_response({"error": t("errors.api.resume_needs_serve")},
                                     status=409)
        # {"lift_usage_limit": true}: the operator knows that the plan's limit is gone before the time the provider
        # gave; without it a usage-limit pause stays (its reset time is the provider's)
        body = await json_object(request) if request.can_read_body else {}
        return web.json_response({"result": await self._context.rt.resume_command(
            await self._run_list.existing(request), lift_limit=body.get("lift_usage_limit") is True)})

    async def redeliver(self, request: web.Request) -> web.Response:
        """Give the run's undeliverable messages (or the one named by ``message_id``) a new set of attempts."""
        if not self._context.live:
            return web.json_response({"error": t("errors.api.redeliver_needs_serve")},
                                     status=409)
        body = await json_object(request) if request.can_read_body else {}
        message_id = str(body.get("message_id") or "").strip() or None
        return web.json_response({"result": await self._context.rt.redeliver_command(await self._run_list.existing(request), message_id)})

    async def hide(self, request: web.Request) -> web.Response:
        """Move the run to the hidden part of this machine's run list. The run itself is not changed."""
        return await self._set_hidden(request, hidden=True)

    async def unhide(self, request: web.Request) -> web.Response:
        return await self._set_hidden(request, hidden=False)

    async def _set_hidden(self, request: web.Request, *, hidden: bool) -> web.Response:
        run = await self._run_list.existing(request)
        try:
            if hidden:
                self._hidden.hide(run)
            else:
                self._hidden.unhide(run)
        except OSError as exc:
            log.warning("hidden runs: the list could not be saved: %s", exc)
            return web.json_response({"error": t("errors.api.hidden_not_saved", path=self._hidden.path(),
                                                 reason=explain_read_failure(exc))}, status=500)
        return web.json_response({"run": run, "hidden": hidden})

    async def delete(self, request: web.Request) -> web.Response:
        """Delete a run that is over, with its local branches, worktrees, trace files and message history. A run
        that cannot be deleted as things stand is answered 409 with the reason and stays in the list."""
        if not self._context.live:
            return web.json_response({"error": t("errors.api.delete_needs_serve")}, status=409)
        run = await self._run_list.existing(request)
        try:
            await self._context.rt.delete_run(run)
        except RunDeletionRefused as exc:
            return web.json_response({"error": str(exc)}, status=409)
        self._run_list.forget_run(run)
        try:
            self._hidden.unhide(run)
        except OSError as exc:  # the run is gone; an id left in the file hides nothing
            log.warning("hidden runs: the id of the deleted run %s stays in the list: %s", run, exc)
        return web.json_response({"run": run, "deleted": True})

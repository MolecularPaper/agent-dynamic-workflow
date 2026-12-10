"""Actions on runs: start, answer, cancel, resume and redeliver, and the rescan of the run list.

They call the same ``Runtime`` methods as the slash commands, so each one is a messenger post like everything
else. ``resume`` and ``redeliver`` need the process that runs the agents and answer 409 on a dashboard that
only observes.
"""

from __future__ import annotations

from aiohttp import web

from src.dashboard import data
from src.dashboard.context import DashboardContext
from src.dashboard.jsonapi import json_object
from src.dashboard.run_list import RunList


class ActionRoutes:
    def __init__(self, context: DashboardContext, run_list: RunList):
        self._context = context
        self._run_list = run_list

    async def refresh_runs(self, request: web.Request) -> web.Response:
        """Rescan the messenger for runs now (an action, so a foreign page cannot trigger it with a GET)."""
        runs = await self._run_list.run_ids(force=True)
        return web.json_response({"result": f"{len(runs)} runs listed", "runs": runs})

    async def start_run(self, request: web.Request) -> web.Response:
        body = await json_object(request)
        instruction = str(body.get("instruction", "")).strip()
        base = str(body.get("base_branch", "main")).strip() or "main"
        if not instruction:
            return web.json_response({"error": "instruction is required"}, status=400)
        run = await self._context.rt.start_run(base, instruction, "dashboard")
        self._run_list.remember_run(run)
        return web.json_response({"run": run, "result": f"run `{run}` started on base `{base}`"})

    async def answer(self, request: web.Request) -> web.Response:
        body = await json_object(request)
        text = str(body.get("text", "")).strip()
        if not text:
            return web.json_response({"error": "text is required"}, status=400)
        asked_budget = body.get("budget_usd")
        try:
            budget = float(asked_budget) if asked_budget else None
        except (TypeError, ValueError):  # a list or a word: refused here, before the run is read
            return web.json_response({"error": "budget_usd must be a number"}, status=400)
        run = await self._run_list.existing(request)
        # The form was drawn from an earlier poll. If the question has been answered meanwhile (e.g. on
        # Discord) the answer would be dropped silently, and if another question opened since, it would
        # be recorded against that one: refuse both and keep the operator's draft.
        questions = data.open_questions(await self._context.rt.loaded_view(run))
        if not questions:
            return web.json_response({"error": f"run {run} has no open question (answered elsewhere?)"}, status=409)
        asked = body.get("question_id")
        if asked and asked != questions[-1].id:
            return web.json_response({"error": f"question {asked} is no longer the open question of run {run} "
                                               "(answered elsewhere, and another question is open now)"}, status=409)
        return web.json_response({"result": await self._context.rt.answer(run, text, budget)})

    async def cancel(self, request: web.Request) -> web.Response:
        return web.json_response({"result": await self._context.rt.cancel(await self._run_list.existing(request))})

    async def resume(self, request: web.Request) -> web.Response:
        if not self._context.live:
            return web.json_response({"error": "resume needs the process that runs the agents: use its "
                                               "dashboard, or /adw resume in Discord"},
                                     status=409)
        # {"lift_usage_limit": true}: the operator knows that the plan's limit is gone before the time the provider
        # gave; without it a usage-limit pause stays (its reset time is the provider's)
        body = await json_object(request) if request.can_read_body else {}
        return web.json_response({"result": await self._context.rt.resume_command(
            await self._run_list.existing(request), lift_limit=body.get("lift_usage_limit") is True)})

    async def redeliver(self, request: web.Request) -> web.Response:
        """Give the run's undeliverable messages (or the one named by ``message_id``) a new set of attempts."""
        if not self._context.live:
            return web.json_response({"error": "redelivery needs the process that runs the agents: use its "
                                               "dashboard"},
                                     status=409)
        body = await json_object(request) if request.can_read_body else {}
        message_id = str(body.get("message_id") or "").strip() or None
        return web.json_response({"result": await self._context.rt.redeliver_command(await self._run_list.existing(request), message_id)})

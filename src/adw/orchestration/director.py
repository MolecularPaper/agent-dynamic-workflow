"""Director: owns the run, talks to the user, HR and the Divisions."""

from __future__ import annotations

import logging
import re

from adw.agents.prompting import render
from adw.agents.schemas import DirectorAnalysis, DirectorReview, DispatchPlan, FinalReport, OrgAssessment
from adw.domain.envelope import Envelope, MsgType, Verdict
from adw.domain.org import HR_DIVISION
from adw.orchestration.base import AgentHandler
from adw.orchestration.context import RunContext
from adw.orchestration.dag import ready, validate_dag
from adw.orchestration.orgchanges import apply_changes
from adw.orchestration.status import render_status

ME = "director"
log = logging.getLogger(__name__)


WORK_ORDER_ID = re.compile(r"W[0-9]+")


def next_free_id(taken: set[str]) -> str:
    n = 1
    while f"W{n}" in taken:
        n += 1
    return f"W{n}"


def normalize_follow_ups(follow_ups: list[dict], known: set[str], divisions: set[str]) -> list[dict]:
    """Make model-proposed follow-up work orders safe to schedule.

    Orders for unknown divisions are dropped (they could never be routed and would block
    finalization); ids colliding with existing orders are renamed, references between the new
    orders follow the rename, and dependencies on unknown ids are removed. Ids that are not of the
    form ``W<n>`` are renamed too, since work item ids become git branch components.
    """
    accepted = [dict(w) for w in follow_ups if w.get("division") in divisions]
    taken = set(known)
    renamed: dict[str, str] = {}
    for wo in accepted:
        ok = WORK_ORDER_ID.fullmatch(wo["id"]) and wo["id"] not in taken
        new_id = wo["id"] if ok else next_free_id(taken)
        renamed[wo["id"]] = new_id
        wo["id"] = new_id
        taken.add(new_id)
    valid = known | {wo["id"] for wo in accepted}
    for wo in accepted:
        deps = [renamed.get(d, d) for d in wo.get("depends_on", [])]
        wo["depends_on"] = [d for d in deps if d in valid and d != wo["id"]]
    graph = {k: [] for k in known} | {wo["id"]: wo["depends_on"] for wo in accepted}
    if validate_dag(graph):  # a cycle among the new orders: keep only dependencies on existing orders
        for wo in accepted:
            wo["depends_on"] = [d for d in wo["depends_on"] if d in known]
    return accepted


class DirectorAgent(AgentHandler):
    async def handle(self, env: Envelope) -> None:
        match env.type:
            case MsgType.DIRECTIVE:
                await self.on_directive(env)
            case MsgType.ANSWER:
                await self.on_answer(env)
            case MsgType.ORG_PROPOSAL:
                await self.on_org_proposal(env)
            case MsgType.ORG_ASSESSMENT:
                await self.on_org_assessment(env)
            case MsgType.SUBMISSION:
                await self.on_submission(env)
            case MsgType.CANCEL:
                await self.cleanup(await self.ctx(env))
            case _:
                return  # ESCALATION and informational messages need no action

    # ------------------------------------------------------------------ intake
    async def _analyze(self, env: Envelope, answers: list[dict] | None = None) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        directive = view.directive
        assert directive is not None
        files = (await self.rt.git.list_files(ctx.work_branch))[:300]
        prompt = render("Analyze the user's directive.", [
            ("Directive", directive.payload["instruction"]),
            ("Base branch", ctx.base_branch),
            ("Answers already given by the user", answers),
            ("Current organization", ctx.org.summary()),
            ("Repository files (run branch)", "\n".join(files)),
            ("Instructions", "Ask questions only if the work cannot proceed without them."
             + (" The user already answered; do not ask again." if answers else "")),
        ])
        analysis, usage = await self.rt.llm(ctx, ME, "director_analyze", prompt, DirectorAnalysis)
        if analysis.questions and not answers:
            await self.rt.send(env.run, MsgType.QUESTION, ME, "user", reply_to=env.id, usage=usage,
                               summary="\n".join(f"{i + 1}. {q}" for i, q in enumerate(analysis.questions)),
                               payload={"kind": "clarification", "questions": analysis.questions,
                                        "analysis": analysis.model_dump()})
            return
        await self.rt.send(env.run, MsgType.ORG_ASSESS_REQUEST, ME, "hr", reply_to=env.id, usage=usage,
                           summary=f"Directive analysis: {analysis.goal}",
                           payload={"analysis": analysis.model_dump(), "answers": answers or []})

    async def on_directive(self, env: Envelope) -> None:
        await self.rt.send(env.run, MsgType.STATUS, ME, "log", summary="Run accepted; analyzing the directive.")
        await self._analyze(env)

    async def on_answer(self, env: Envelope) -> None:
        view = await self.view(env)
        question = view.get(env.reply_to or "")
        if question is None:
            return
        if question.payload.get("kind") == "budget":
            await self.rt.resume_pending(env.run)
            return
        answers = [{"question": q, "answer": env.payload.get("text", "")} for q in question.payload.get("questions", [])]
        await self._analyze(env, answers=answers or [{"answer": env.payload.get("text", "")}])

    # ------------------------------------------------------------------ organization
    async def on_org_proposal(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        request = view.last(MsgType.ORG_ASSESS_REQUEST)
        prompt = render("HR proposes organization changes. Review them.", [
            ("Directive analysis", request.payload.get("analysis") if request else None),
            ("Current organization", ctx.org.summary()),
            ("Proposal", env.payload),
            ("Instructions", "APPROVE when every change is justified by the directive; otherwise FEEDBACK with "
                             "precise corrections. REJECT is not available to you."),
        ])
        review, usage = await self.rt.llm(ctx, ME, "director_review_org", prompt, DirectorReview)
        verdict = Verdict(review.verdict)
        comments = review.comments
        verdict, comments = await self.enforce_limits(env, view, None, ME, verdict, comments, scope="org",
                                                      escalate_to="user")
        forced = verdict == Verdict.APPROVE and review.verdict != "APPROVE"
        if verdict == Verdict.APPROVE:
            changes = OrgAssessment.model_validate(env.payload).changes
            try:
                await self.rt.apply_org(ctx, lambda org: apply_changes(org, changes),
                                        f"organization change approved ({len(changes)} changes)")
            except (ValueError, KeyError) as exc:
                if forced:  # review limit reached: continue with the current organization
                    comments = f"{comments}\nChanges not applied ({exc}); continuing with the current organization."
                else:
                    verdict, comments = Verdict.FEEDBACK, f"The proposal cannot be applied: {exc}"
        await self.rt.send(env.run, MsgType.REVIEW, ME, "hr", reply_to=env.id, usage=usage,
                           summary=comments[:1500],
                           payload={"verdict": verdict.value, "comments": comments, "scope": "org",
                                    "required_changes": review.required_changes})

    async def on_org_assessment(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        request = view.last(MsgType.ORG_ASSESS_REQUEST)
        analysis = request.payload.get("analysis") if request else {}
        divisions = [d.id for d in ctx.org.divisions]

        async def check(plan: DispatchPlan) -> str | None:
            ids = [w.id for w in plan.work_orders]
            if len(set(ids)) != len(ids) or not ids:
                return "work order ids must be unique and at least one work order is required"
            malformed = [i for i in ids if not WORK_ORDER_ID.fullmatch(i)]
            if malformed:
                return f"work order ids must look like W1, W2, ... (got {malformed})"
            bad = [w.division for w in plan.work_orders if w.division not in divisions]
            if bad:
                return f"unknown divisions {bad}; valid: {divisions}"
            return validate_dag({w.id: w.depends_on for w in plan.work_orders})

        prompt = render("Dispatch the directive to divisions as work orders.", [
            ("Directive analysis", analysis),
            ("Organization", ctx.org.summary()),
            ("Instructions", "Use ids W1, W2, ... Each work order goes to one division. Use depends_on "
                             "when a division needs another division's merged result."),
        ])
        plan, usage = await self.rt.llm(ctx, ME, "director_dispatch", prompt, DispatchPlan, check=check)
        orders = [w.model_dump() for w in plan.work_orders]
        org_changed = any(
            e.type == MsgType.REVIEW and e.payload.get("scope") == "org" and e.verdict == Verdict.APPROVE
            and getattr(view.get(e.reply_to or ""), "type", None) == MsgType.ORG_PROPOSAL
            for e in view.envelopes
        )
        if org_changed and not any(o["division"] == HR_DIVISION for o in orders):
            orders.append({
                "id": next_free_id({o["id"] for o in orders}), "division": HR_DIVISION,
                "objective": "Update the human readable organization chart (.adw/org/ORG_CHART.md) to reflect "
                             "the organization changes made in this run, including the rationale of each change.",
                "deliverables": [".adw/org/ORG_CHART.md"], "acceptance_criteria": ["chart matches registry.yaml"],
                "depends_on": [o["id"] for o in orders],
            })
        await self.rt.send(env.run, MsgType.DISPATCH_PLAN, ME, "log", reply_to=env.id, usage=usage,
                           summary=plan.status_note or f"{len(orders)} work orders", payload={"work_orders": orders})
        await self.schedule(ctx)

    # ------------------------------------------------------------------ scheduling
    async def plan_orders(self, ctx: RunContext) -> dict[str, dict]:
        view = await self.rt.view(ctx.run)
        orders: dict[str, dict] = {}
        for plan in view.of_type(MsgType.DISPATCH_PLAN):
            for wo in plan.payload.get("work_orders", []):
                orders.setdefault(wo["id"], wo)
        return orders

    async def schedule(self, ctx: RunContext) -> None:
        view = await self.rt.view(ctx.run)
        orders = await self.plan_orders(ctx)
        graph = {k: v.get("depends_on", []) for k, v in orders.items()}
        done = {k for k in orders if view.is_approved(k)}
        issued = {k for k in orders if view.is_issued(k)}
        for wo_id in ready(graph, done, issued):
            wo = orders[wo_id]
            head = ctx.org.division_head(wo["division"])
            await self.rt.send(ctx.run, MsgType.WORK_ORDER, ME, head, work_item=wo_id, branch=ctx.work_branch,
                               summary=wo["objective"][:1500], payload=wo)
        if orders and done == set(orders) and not view.finished:
            await self.finalize(ctx)

    # ------------------------------------------------------------------ reviews
    async def on_submission(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        orders = await self.plan_orders(ctx)
        # The verdict may already be on the ledger: the handler is re-run when a budget or usage-limit pause
        # (or a crash) hit finalize below. The review turn is the most expensive one and a second decision could
        # contradict the first, so only the scheduling is repeated.
        done = [r for r in view.replies_to(env.id) if r.type == MsgType.REVIEW and r.sender == ME]
        if done:
            await self.schedule(ctx)
            return
        wo = orders.get(env.work_item or "", {})
        prompt = render(f"Division result for work order {env.work_item}. Review it.", [
            ("Work order", wo),
            ("Directive", view.directive.payload.get("instruction") if view.directive else None),
            ("Submission", env.payload),
            ("How to inspect", f"Each merge commit in `merges` was merged into `{ctx.work_branch}`; use "
                               "view_diff(base='<commit>^1', head='<commit>') or read_file_at on the run branch."),
            ("Other divisions", [{"id": k, "division": v["division"]} for k, v in orders.items()]),
        ])
        review, usage = await self.rt.llm(ctx, ME, "director_review", prompt, DirectorReview,
                                          work_item=env.work_item)
        verdict, comments = await self.enforce_limits(env, view, env.work_item, ME, Verdict(review.verdict),
                                                      review.comments, escalate_to="user")
        await self.rt.send(env.run, MsgType.REVIEW, ME, env.sender, work_item=env.work_item, reply_to=env.id,
                           usage=usage, summary=comments[:1500],
                           payload={"verdict": verdict.value, "comments": comments,
                                    "required_changes": review.required_changes})
        follow = normalize_follow_ups([w.model_dump() for w in review.follow_up_work_orders], set(orders),
                                      {d.id for d in ctx.org.divisions})
        if follow:
            await self.rt.send(env.run, MsgType.DISPATCH_PLAN, ME, "log", reply_to=env.id,
                               summary=f"{len(follow)} follow-up work orders", payload={"work_orders": follow})
        if verdict == Verdict.APPROVE:
            await self.rt.send(env.run, MsgType.STATUS, ME, "log", summary=f"{env.work_item} approved.")
        await self.schedule(ctx)

    # ------------------------------------------------------------------ completion
    async def finalize(self, ctx: RunContext) -> None:
        view = await self.rt.view(ctx.run)
        checks = await self.rt.run_checks(ctx.work_branch)
        prompt = render("All work orders are approved. Write the final report for the user.", [
            ("Directive", view.directive.payload.get("instruction") if view.directive else None),
            ("Status", render_status(view)),
            ("Final checks on the run branch", checks),
            ("Instructions", "Report what was changed, how it was verified, open issues and escalations."),
        ])
        report, usage = await self.rt.llm(ctx, ME, "director_final", prompt, FinalReport)
        body = f"{report.summary}\n\n{report.details}\n\n" + "\n".join(f"- risk: {r}" for r in report.risks)
        pr_url = None
        delivery_error = None
        try:
            pr_url = await self.rt.deliver(ctx, report.title, body + f"\n\nADW run `{ctx.run}`")
        except Exception as exc:  # noqa: BLE001 - reported in the final report
            delivery_error = str(exc)
        summary = report.summary + (f"\nPR: {pr_url}" if pr_url else "") + (
            f"\nDelivery failed: {delivery_error}" if delivery_error else "")
        await self.rt.send(ctx.run, MsgType.FINAL_REPORT, ME, "user", usage=usage, branch=ctx.work_branch,
                           summary=summary[:1800],
                           payload={**report.model_dump(), "checks": checks, "pr_url": pr_url,
                                    "delivery_error": delivery_error})
        await self.cleanup(ctx)

    async def cleanup(self, ctx: RunContext) -> None:
        """Release the run's worktrees when it is delivered or cancelled (a stalled run is released by
        cancelling it)."""
        try:
            await self.rt.cleanup_run(ctx)
        except Exception:  # noqa: BLE001 - cleanup must not fail the run
            log.exception("cleanup of run %s failed", ctx.run)

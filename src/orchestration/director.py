"""Director: owns the run, talks to the user, HR and the Divisions."""

from __future__ import annotations

import logging
import re

from src.agents.prompting import render
from src.agents.schemas import DirectorAnalysis, DirectorReview, DispatchPlan, FinalReport, OrgAssessment
from src.domain.address import DIRECTOR, HR, LOG, USER
from src.domain.envelope import SUMMARY_CHARS, Envelope, MsgType, Verdict
from src.domain.org import HR_DIVISION
from src.domain.seed import DEVELOP_DEPARTMENT
from src.domain.work import BUDGET_QUESTION, CLARIFICATION_QUESTION, ORG_SCOPE, WORK_SCOPE, RunView, scope_of
from src.orchestration.base import AgentHandler
from src.orchestration.context import RunContext
from src.orchestration.dag import ready, validate_dag
from src.orchestration.delivery import CheckResult
from src.orchestration.orgchanges import apply_changes
from src.orchestration.ownership import normalize_path, ownership_problem, shared_paths
from src.orchestration.status import render_status
from src.tools.base import ToolDenied
from src.tools.shell import allowed_argv

ME = DIRECTOR
log = logging.getLogger(__name__)


_ORDER_PREFIX = "W"  # a work order id is this letter and a number: W1, W2, ...
_WORK_ORDER_ID = re.compile(rf"{_ORDER_PREFIX}[0-9]+")
PLANNING_RULES = (
    "Give every work order the `paths` it creates or changes (files, or directories that cover everything "
    "under them). Two work orders must not share a path unless one lists the other in `depends_on`: orders that "
    "edit the same files at the same time cannot be merged without redoing one of them."
)
_CHECK_COMMANDS = "check_commands"  # DISPATCH_PLAN payload key: the commands of the run's final checks
_CHECK_FIX_OUTPUT = 1500  # characters of a failing check's output quoted in the work order that fixes it
_CHECK_FIX = "check_fix"  # payload kind of a DISPATCH_PLAN that orders the fix of failing final checks
_MAX_CHECK_FIX_ROUNDS = 2  # work orders that fix failing final checks before the run reports the failure
_LISTED_FILES = 300  # repository files listed in the prompt that analyzes the directive
_OBJECTIVE_CHARS = 300  # characters of a work order's objective quoted in the Director's review prompt
_REPORT_SUMMARY_CHARS = 1800  # characters of the FINAL_REPORT summary (report, PR link, delivery error)
_ORG_CHART_PATH = ".adw/org/ORG_CHART.md"  # the organization chart HR keeps for readers


def check_rules(allowed: list[str]) -> str:
    """What the dispatch prompt says about the ``check_commands`` of the plan."""
    return (
        "In `check_commands`, name the commands that verify the whole result: the repository's own test and lint "
        "commands as its CI configuration, build files or README give them (read them with your tools instead of "
        "guessing), or the ones this work sets up. The runtime runs each of them on the run branch when every "
        "work order is approved, and orders a fix when one fails. Each must be a single command without shell "
        f"operators that begins with one of {allowed}. Leave the list empty when no such command verifies the "
        "result."
    )


def check_commands_problem(commands: list[str], allowed: list[str]) -> str | None:
    """Why the check commands of a plan cannot be taken: the runtime would not run one of them."""
    refused = []
    for command in commands:
        try:
            allowed_argv(command, allowed)
        except (ToolDenied, ValueError):  # ValueError: quoting that cannot be split into arguments
            refused.append(command)
    if not refused:
        return None
    return (f"check_commands must be single commands without shell operators that begin with one of {allowed}; "
            f"not accepted: {refused}. Leave the list empty when no such command verifies the result.")


def planned_checks(view: RunView) -> list[str]:
    """The check commands of a run: those of its dispatch plan (follow-up and fix plans carry none)."""
    for plan in view.of_type(MsgType.DISPATCH_PLAN):
        if _CHECK_COMMANDS in plan.payload:
            return list(plan.payload[_CHECK_COMMANDS])
    return []


def next_free_id(taken: set[str]) -> str:
    n = 1
    while f"{_ORDER_PREFIX}{n}" in taken:
        n += 1
    return f"{_ORDER_PREFIX}{n}"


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
        ok = _WORK_ORDER_ID.fullmatch(wo["id"]) and wo["id"] not in taken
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
        files = (await self.rt.git.list_files(ctx.work_branch))[:_LISTED_FILES]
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
            await self.rt.send(env.run, MsgType.QUESTION, ME, USER, reply_to=env.id, usage=usage,
                               summary="\n".join(f"{i + 1}. {q}" for i, q in enumerate(analysis.questions)),
                               payload={"kind": CLARIFICATION_QUESTION, "questions": analysis.questions,
                                        "analysis": analysis.model_dump()})
            return
        await self.rt.send(env.run, MsgType.ORG_ASSESS_REQUEST, ME, HR, reply_to=env.id, usage=usage,
                           summary=f"Directive analysis: {analysis.goal}",
                           payload={"analysis": analysis.model_dump(), "answers": answers or []})

    async def on_directive(self, env: Envelope) -> None:
        await self.rt.send(env.run, MsgType.STATUS, ME, LOG, summary="Run accepted; analyzing the directive.")
        await self._analyze(env)

    async def on_answer(self, env: Envelope) -> None:
        view = await self.view(env)
        question = view.get(env.reply_to or "")
        if question is None:
            return
        if question.payload.get("kind") == BUDGET_QUESTION:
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
        ruling = await self.enforce_limits(env, view, None, ME, Verdict(review.verdict), review.comments,
                                           scope=ORG_SCOPE, escalate_to=USER, usage=usage)
        verdict, comments, usage = ruling.verdict, ruling.comments, ruling.usage
        extra = dict(ruling.extra)
        if verdict == Verdict.REJECT:
            # The review limit was reached without an approval: the proposal is not applied. The run goes on
            # with the organization it has (HR is told so with an APPROVE that changes nothing).
            verdict = Verdict.APPROVE
            comments = f"{comments}\nThe proposal was not applied; the run continues with the current organization."
            extra = {"forced": True, "applied": False, "decided_by": ME}
        elif verdict == Verdict.APPROVE:
            changes = OrgAssessment.model_validate(env.payload).changes
            try:
                await self.rt.apply_org(ctx, lambda org: apply_changes(org, changes),
                                        f"organization change approved ({len(changes)} changes)")
            except (ValueError, KeyError) as exc:
                if ruling.forced:  # review_limit_action "accept": continue with the current organization
                    comments = f"{comments}\nChanges not applied ({exc}); continuing with the current organization."
                    extra["applied"] = False
                else:
                    verdict, comments = Verdict.FEEDBACK, f"The proposal cannot be applied: {exc}"
        await self.rt.send(env.run, MsgType.REVIEW, ME, HR, reply_to=env.id, usage=usage,
                           summary=comments[:SUMMARY_CHARS],
                           payload={"verdict": verdict.value, "comments": comments, "scope": ORG_SCOPE,
                                    "required_changes": review.required_changes, **extra})

    async def on_org_assessment(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        request = view.last(MsgType.ORG_ASSESS_REQUEST)
        analysis = request.payload.get("analysis") if request else {}
        divisions = [d.id for d in ctx.org.divisions]
        allowed = self.rt.cfg.tools.allowed_commands

        async def check(plan: DispatchPlan) -> str | None:
            ids = [w.id for w in plan.work_orders]
            if len(set(ids)) != len(ids) or not ids:
                return "work order ids must be unique and at least one work order is required"
            malformed = [i for i in ids if not _WORK_ORDER_ID.fullmatch(i)]
            if malformed:
                return f"work order ids must look like W1, W2, ... (got {malformed})"
            bad = [w.division for w in plan.work_orders if w.division not in divisions]
            if bad:
                return f"unknown divisions {bad}; valid: {divisions}"
            problem = validate_dag({w.id: w.depends_on for w in plan.work_orders})
            if not problem and enforce:
                problem = ownership_problem({w.id: (w.paths, list(w.depends_on)) for w in plan.work_orders},
                                            "work order")
            return problem or check_commands_problem(plan.check_commands, allowed)

        enforce = self.rt.cfg.workflow.enforces_ownership
        prompt = render("Dispatch the directive to divisions as work orders.", [
            ("Directive analysis", analysis),
            ("Organization", ctx.org.summary()),
            ("Instructions", "Use ids W1, W2, ... Each work order goes to one division. Use depends_on "
                             "when a division needs another division's merged result."),
            ("Planning rules", PLANNING_RULES if enforce else None),
            ("Final checks", check_rules(allowed)),
        ])
        plan, usage = await self.rt.llm(ctx, ME, "director_dispatch", prompt, DispatchPlan, check=check)
        orders = [{**w.model_dump(), "paths": [normalize_path(p) for p in w.paths]} for w in plan.work_orders]
        org_changed = any(
            e.type == MsgType.REVIEW and e.payload.get("scope") == ORG_SCOPE and e.verdict == Verdict.APPROVE
            and e.payload.get("applied", True)
            and getattr(view.get(e.reply_to or ""), "type", None) == MsgType.ORG_PROPOSAL
            for e in view.envelopes
        )
        if org_changed and not any(o["division"] == HR_DIVISION for o in orders):
            orders.append({
                "id": next_free_id({o["id"] for o in orders}), "division": HR_DIVISION,
                "objective": f"Update the human readable organization chart ({_ORG_CHART_PATH}) to reflect "
                             "the organization changes made in this run, including the rationale of each change.",
                "deliverables": [_ORG_CHART_PATH], "acceptance_criteria": ["chart matches registry.yaml"],
                "depends_on": [o["id"] for o in orders],
            })
        await self.rt.send(env.run, MsgType.DISPATCH_PLAN, ME, LOG, reply_to=env.id, usage=usage,
                           summary=plan.status_note or f"{len(orders)} work orders",
                           payload={"work_orders": orders, _CHECK_COMMANDS: list(dict.fromkeys(plan.check_commands))})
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
        # Orders in progress hold their paths: a follow-up order on the same files (a fix for a defect an open
        # order is already working on, the same request written twice) is issued when the open one is
        # approved, not next to it.
        enforce = self.rt.cfg.workflow.enforces_ownership
        open_now = issued - done
        for wo_id in ready(graph, done, issued):
            wo = orders[wo_id]
            if enforce and any(shared_paths(wo.get("paths") or [], orders[o].get("paths") or []) for o in open_now):
                continue  # issued by a later schedule() once the overlapping order is approved
            head = ctx.org.division_head(wo["division"])
            await self.rt.send(ctx.run, MsgType.WORK_ORDER, ME, head, work_item=wo_id, branch=ctx.work_branch,
                               summary=wo["objective"][:SUMMARY_CHARS], payload=wo)
            open_now.add(wo_id)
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
            ("Every work order of this run", [
                {"id": k, "division": v["division"],
                 "objective": str(v.get("objective", ""))[:_OBJECTIVE_CHARS], "paths": v.get("paths") or [],
                 "state": "approved" if view.is_approved(k) else "in progress" if view.is_issued(k) else "waiting"}
                for k, v in orders.items()]),
            ("Follow-up work orders", "Add one only for work that no order above covers. An order that is in "
                                      "progress or waiting already owns its objective: name it in your comments "
                                      "instead of ordering the same work again, in any wording or language."),
        ])
        review, usage = await self.rt.llm(ctx, ME, "director_review", prompt, DirectorReview,
                                          work_item=env.work_item)
        # No superior rules for the Director: at the round limit the order is closed with its open issues and
        # marked forced, and the final report lists it as unresolved.
        ruling = await self.enforce_limits(env, view, env.work_item, ME, Verdict(review.verdict), review.comments,
                                           escalate_to=USER, usage=usage)
        verdict, comments = ruling.verdict, ruling.comments
        await self.rt.send(env.run, MsgType.REVIEW, ME, env.sender, work_item=env.work_item, reply_to=env.id,
                           usage=ruling.usage, summary=comments[:SUMMARY_CHARS],
                           payload={"verdict": verdict.value, "comments": comments,
                                    "required_changes": review.required_changes, **ruling.extra})
        follow = normalize_follow_ups([w.model_dump() for w in review.follow_up_work_orders], set(orders),
                                      {d.id for d in ctx.org.divisions})
        if follow:
            await self.rt.send(env.run, MsgType.DISPATCH_PLAN, ME, LOG, reply_to=env.id,
                               summary=f"{len(follow)} follow-up work orders", payload={"work_orders": follow})
        if verdict == Verdict.APPROVE:
            await self.rt.send(env.run, MsgType.STATUS, ME, LOG, summary=f"{env.work_item} approved.")
        await self.schedule(ctx)

    # ------------------------------------------------------------------ completion
    async def finalize(self, ctx: RunContext) -> None:
        view = await self.rt.view(ctx.run)
        checks = await self.rt.run_checks(ctx.work_branch, planned_checks(view))
        failed = [c for c in checks if c["exit_code"] != 0]
        # Only a command that ran can be made to pass by changing the code: one that was not run is reported.
        if await self._order_check_fix(ctx, view, [c for c in failed if c["exit_code"] is not None]):
            return  # a work order to make the checks pass went out: finalize runs again when it is approved
        unresolved = sorted({e.work_item for e in view.of_type(MsgType.REVIEW)
                             if e.sender == ME and e.work_item and e.payload.get("forced")
                             and scope_of(e) == WORK_SCOPE})
        prompt = render("All work orders are approved. Write the final report for the user.", [
            ("Directive", view.directive.payload.get("instruction") if view.directive else None),
            ("Status", render_status(view)),
            ("Final checks on the run branch", checks),
            ("Work orders closed at the review limit with open issues (report them as unresolved)", unresolved),
            ("Instructions", "Report what was changed, how it was verified, open issues and escalations. A "
                             "failing check or an unresolved work order means the directive is not fully met, "
                             "and a check that was not run means the result is not verified by it: say so in "
                             "the first sentence of the summary."),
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
        await self.rt.send(ctx.run, MsgType.FINAL_REPORT, ME, USER, usage=usage, branch=ctx.work_branch,
                           summary=summary[:_REPORT_SUMMARY_CHARS],
                           payload={**report.model_dump(), "checks": checks, "checks_passed": not failed,
                                    "unresolved_work_orders": unresolved, "pr_url": pr_url,
                                    "delivery_error": delivery_error})
        await self.cleanup(ctx)

    @staticmethod
    def _fix_division(org) -> str:
        """Who gets the order to fix failing checks: the division of the ``develop`` department. ``develop`` is
        a required department (``apply_org`` refuses a change that removes it), so the fallback is only reached
        with a registry edited by hand; even then the order does not go to HR, which heads the division list
        of the seeded registry, while another division exists."""
        for division in org.divisions:
            if any(dept.id == DEVELOP_DEPARTMENT for dept in org.departments_of(division.id)):
                return division.id
        return next((d.id for d in org.divisions if d.id != HR_DIVISION), org.divisions[0].id)

    async def _order_check_fix(self, ctx: RunContext, view: RunView, failed: list[CheckResult]) -> bool:
        """Order the fix of failing final checks instead of reporting them. The commands, exit codes and output
        tails are the work order's objective, so "done" is decided by the commands and not by a reviewer's
        reading. Bounded by ``_MAX_CHECK_FIX_ROUNDS``; returns False when no order went out (nothing failed, or
        the rounds are spent: the run then ends with ``checks_passed: false``)."""
        rounds = sum(1 for p in view.of_type(MsgType.DISPATCH_PLAN) if p.payload.get("kind") == _CHECK_FIX)
        if not failed or rounds >= _MAX_CHECK_FIX_ROUNDS:
            return False
        orders = await self.plan_orders(ctx)
        division = self._fix_division(ctx.org)
        failures = "\n\n".join(f"$ {c['command']}\nexit code {c['exit_code']}\n{c['output'][-_CHECK_FIX_OUTPUT:]}"
                                 for c in failed)
        order = {
            "id": next_free_id(set(orders)), "division": division,
            "objective": "The final checks fail on the run branch. Make every command below exit with 0 by "
                         "fixing the code (or a test that is wrong); do not delete, skip or weaken a test or a "
                         f"check to get there.\n\n{failures}",
            "deliverables": [], "depends_on": [], "paths": [],
            "acceptance_criteria": [f"`{c['command']}` exits with 0 on the run branch" for c in failed],
        }
        await self.rt.send(ctx.run, MsgType.DISPATCH_PLAN, ME, LOG,
                           summary=f"final checks failed ({len(failed)} of them): fix round {rounds + 1} of "
                                   f"{_MAX_CHECK_FIX_ROUNDS}",
                           payload={"work_orders": [order], "kind": _CHECK_FIX})
        await self.schedule(ctx)
        return True

    async def cleanup(self, ctx: RunContext) -> None:
        """Release the run's worktrees when it is delivered or cancelled (a stalled run is released by
        cancelling it)."""
        try:
            await self.rt.cleanup_run(ctx)
        except Exception:  # noqa: BLE001 - cleanup must not fail the run
            log.exception("cleanup of run %s failed", ctx.run)

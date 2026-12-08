"""Division role.

The same logic serves three kinds of division heads:
- ``div:<id>`` agents of multi-department divisions,
- ``hr`` for the HR division,
- ``mgr:<dept>`` when a division has a single department (the Manager acts as Division).
"""

from __future__ import annotations

from src.agents.prompting import render
from src.agents.schemas import DivisionPlan, FeedbackRouting, ReviewDecision
from src.domain.address import (
    DIRECTOR,
    HR,
    KIND_DIVISION,
    KIND_MANAGER,
    LOG,
    is_kind,
    manager_address,
    unit_of,
)
from src.domain.envelope import SUMMARY_CHARS, Envelope, MsgType, Verdict
from src.domain.org import HR_DIVISION, Role
from src.domain.work import child_item, department_of, is_below, root_item
from src.gitops import naming
from src.orchestration.base import APPROVED_COMMENTS, AgentHandler, history_of, routing_check
from src.orchestration.context import RunContext
from src.orchestration.dag import ready, validate_dag
from src.orchestration.ownership import normalize_path, ownership_problem

PLANNING_RULES = (
    "Give every department order the `paths` it creates or changes (files, or directories that cover everything "
    "under them), inside the paths of the work order when it names any. Two departments must not share a path "
    "unless one lists the other in `depends_on` (it then starts from the other's merged result). State in "
    "`contracts` what the departments must agree on before they start: interfaces, data formats, file layout."
)
_MERGE_NOTE_CHARS = 1000  # characters of a department's summary kept in the MERGE_NOTICE of its merge


class DivisionLogic(AgentHandler):
    """Division behaviour for a given head address."""

    def division_of(self, ctx: RunContext, head: str) -> str:
        if head == HR:
            return HR_DIVISION
        if is_kind(head, KIND_DIVISION):
            return unit_of(head)
        return ctx.org.department(unit_of(head)).division

    def extra_role(self, head: str) -> Role | None:
        return Role.DIVISION if is_kind(head, KIND_MANAGER) else None

    # ------------------------------------------------------------------ dispatch
    async def on_work_order(self, env: Envelope, head: str) -> None:
        ctx = await self.ctx(env)
        division = self.division_of(ctx, head)
        depts = [d.id for d in ctx.org.departments_of(division)]
        wo = env.payload
        enforce = self.rt.cfg.workflow.enforces_ownership
        contracts = str(wo.get("contracts", ""))
        if len(depts) == 1:
            orders = [{"department": depts[0], "objective": wo.get("objective", ""),
                       "acceptance_criteria": wo.get("acceptance_criteria", []), "depends_on": [],
                       "paths": wo.get("paths", [])}]
            usage = None
        else:
            async def check(plan: DivisionPlan) -> str | None:
                ids = [o.department for o in plan.orders]
                if not ids or len(set(ids)) != len(ids):
                    return "give at most one order per department and at least one order"
                bad = [i for i in ids if i not in depts]
                if bad:
                    return f"departments {bad} are not in this division; valid: {depts}"
                problem = validate_dag({o.department: [d for d in o.depends_on] for o in plan.orders})
                if not problem and enforce:
                    problem = ownership_problem({o.department: (o.paths, list(o.depends_on)) for o in plan.orders},
                                                "department")
                return problem

            prompt = render(f"Director work order {env.work_item} for your division. Split it per department.", [
                ("Work order", wo),
                ("Departments of the division", [
                    {"id": d.id, "name": d.name, "specialty": d.specialty} for d in ctx.org.departments_of(division)
                ]),
                ("Instructions", "Only include departments that have work to do. Use depends_on (department ids) "
                                 "when a department needs another department's merged result first."),
                ("Planning rules", PLANNING_RULES if enforce else None),
            ])
            plan, usage = await self.rt.llm(ctx, head, "division_dispatch", prompt, DivisionPlan,
                                            work_item=env.work_item, check=check, extra_role=self.extra_role(head))
            orders = [{**o.model_dump(), "paths": [normalize_path(p) for p in o.paths]} for o in plan.orders]
            contracts = "\n\n".join(c for c in (contracts, plan.contracts) if c.strip())
        await self.rt.send(env.run, MsgType.DIVISION_PLAN, head, LOG, work_item=env.work_item, reply_to=env.id,
                           usage=usage, summary=f"{len(orders)} department orders",
                           payload={"orders": orders, "contracts": contracts})
        await self.schedule(ctx, head, env.work_item or "")

    def _orders(self, view, work_item: str) -> list[dict]:
        plan = view.last(MsgType.DIVISION_PLAN, work_item=work_item)
        return plan.payload.get("orders", []) if plan else []

    def _contracts(self, view, work_item: str) -> str:
        plan = view.last(MsgType.DIVISION_PLAN, work_item=work_item)
        return str(plan.payload.get("contracts", "")) if plan else ""

    async def schedule(self, ctx: RunContext, head: str, work_item: str) -> None:
        view = await self.rt.view(ctx.run)
        orders = {o["department"]: o for o in self._orders(view, work_item)}
        graph = {d: o.get("depends_on", []) for d, o in orders.items()}
        done = {d for d in orders if view.is_approved(child_item(work_item, d))}
        issued = {d for d in orders if view.is_issued(child_item(work_item, d))}
        director_wo = view.last(MsgType.WORK_ORDER, work_item=work_item)
        for dept in ready(graph, done, issued):
            order = orders[dept]
            await self.rt.send(ctx.run, MsgType.WORK_ORDER, head, manager_address(dept),
                               work_item=child_item(work_item, dept),
                               branch=naming.dept_branch(ctx.run, child_item(work_item, dept)),
                               summary=order["objective"][:SUMMARY_CHARS],
                               payload={**order, "contracts": self._contracts(view, work_item),
                                        "division_objective": director_wo.payload if director_wo else {}})
        if orders and done == set(orders) and view.open_for_submission(work_item):
            merges = [
                {"department": department_of(e.work_item), "commit": e.payload.get("commit"),
                 "summary": e.summary}
                for e in view.of_type(MsgType.MERGE_NOTICE)
                if e.work_item and is_below(e.work_item, work_item) and e.payload.get("target") == ctx.work_branch
            ]
            await self.rt.send(ctx.run, MsgType.SUBMISSION, head, DIRECTOR, work_item=work_item,
                               branch=ctx.work_branch, summary=f"Division result for {work_item}",
                               payload={"merges": merges})

    # ------------------------------------------------------------------ review of departments
    async def on_submission(self, env: Envelope, head: str) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        wi = env.work_item or ""
        parent_wi = root_item(wi)
        dept_branch = naming.dept_branch(ctx.run, wi)
        # Approved before and only failed to merge (another department landed first): merged at once after
        # its synchronization, without a second review turn in which the next merge would land.
        approved = self.approved_before_conflict(view, wi, head)
        keep = {APPROVED_COMMENTS: approved} if approved else {}
        probe = await self.rt.git.can_merge(ctx.work_branch, dept_branch)
        if not probe.merged:
            verdict = await self.conflict_review(env, view, wi, head, ctx.work_branch, probe.conflicts,
                                                 escalate_to=DIRECTOR, extra=keep)
            if verdict == Verdict.REJECT:  # the Manager's on_superior_review resets and re-dispatches
                await self.rt.git.reset_branch(dept_branch, ctx.work_branch)
            return
        extra: dict = {}
        if approved:
            verdict, comments, usage = Verdict.APPROVE, str(approved), None
        elif is_kind(head, KIND_MANAGER) and env.sender == head:
            verdict, comments, usage = Verdict.APPROVE, "Single-department division: accepted for Director review.", None
        else:
            order = next((o for o in self._orders(view, parent_wi) if o["department"] == department_of(wi)), {})
            inspect = f"view_diff(base='{ctx.work_branch}', head='{dept_branch}')"
            prompt = render(f"Department result for {wi}. Review it before it is merged into the run branch.", [
                ("Department order", order),
                ("Submission", env.payload),
                ("How to inspect", inspect),
                ("History", history_of(view, wi)),
            ])
            decision, usage = await self.rt.llm(ctx, head, "division_review", prompt, ReviewDecision, work_item=wi,
                                                extra_role=self.extra_role(head))
            ruling = await self.enforce_limits(env, view, wi, head, decision.verdict, decision.comments,
                                               usage=usage, superior=DIRECTOR,
                                               required_changes=decision.required_changes, inspect=inspect)
            verdict, comments, usage, extra = ruling.verdict, ruling.comments, ruling.usage, ruling.extra
        commit = None
        if verdict == Verdict.APPROVE:
            result = await self.rt.git.merge(ctx.work_branch, dept_branch, f"Merge {wi} into run branch")
            if not result.merged:  # raced with another merge
                verdict = await self.conflict_review(env, view, wi, head, ctx.work_branch, result.conflicts,
                                                     comments=f"merge conflict in {result.conflicts}",
                                                     escalate_to=DIRECTOR, usage=usage,
                                                     extra={APPROVED_COMMENTS: comments, **extra})
                if verdict == Verdict.REJECT:
                    await self.rt.git.reset_branch(dept_branch, ctx.work_branch)
                return
            commit = result.commit
        await self.rt.send(env.run, MsgType.REVIEW, head, env.sender, work_item=wi, reply_to=env.id, usage=usage,
                           summary=comments[:SUMMARY_CHARS],
                           payload={"verdict": verdict.value, "comments": comments, **extra})
        if verdict == Verdict.APPROVE:
            await self.rt.send(env.run, MsgType.MERGE_NOTICE, head, LOG, work_item=wi, branch=ctx.work_branch,
                               summary=env.payload.get("summary", "")[:_MERGE_NOTE_CHARS],
                               payload={"source": dept_branch, "target": ctx.work_branch, "commit": commit})
        elif verdict == Verdict.REJECT:
            await self.rt.git.reset_branch(dept_branch, ctx.work_branch)
        await self.schedule(ctx, head, parent_wi)

    # ------------------------------------------------------------------ feedback from the Director
    async def on_director_review(self, env: Envelope, head: str) -> None:
        if env.verdict != Verdict.FEEDBACK:
            return
        ctx = await self.ctx(env)
        view = await self.view(env)
        wi = env.work_item or ""
        orders = self._orders(view, wi)
        depts = [o["department"] for o in orders]
        if len(depts) == 1:
            targets = [{"child": depts[0], "instructions": env.payload.get("comments", "")
                        + "\n" + "\n".join(env.payload.get("required_changes", []))}]
            usage = None
        else:
            prompt = render(f"The Director gave feedback on {wi}. Route it to the departments that must act.", [
                ("Feedback", env.payload), ("Department orders", orders),
            ])
            routing, usage = await self.rt.llm(ctx, head, "division_route_feedback", prompt, FeedbackRouting,
                                               work_item=wi, check=routing_check(depts, "departments"),
                                               extra_role=self.extra_role(head))
            targets = [t.model_dump() for t in routing.targets]
        for t in targets:
            await self.rt.send(env.run, MsgType.REVIEW, head, manager_address(t['child']),
                               work_item=child_item(wi, t['child']), reply_to=env.id, usage=usage,
                               summary=t["instructions"][:SUMMARY_CHARS],
                               payload={"verdict": Verdict.FEEDBACK.value, "comments": t["instructions"],
                                        "from_director": True})
            usage = None


class DivisionAgent(AgentHandler):
    """``div:<id>`` addresses."""

    def __init__(self, rt):
        super().__init__(rt)
        self.logic = DivisionLogic(rt)

    async def handle(self, env: Envelope) -> None:
        head = env.to
        if env.type == MsgType.WORK_ORDER:
            await self.logic.on_work_order(env, head)
        elif env.type == MsgType.SUBMISSION:
            await self.logic.on_submission(env, head)
        elif env.type == MsgType.REVIEW and env.sender == DIRECTOR:
            await self.logic.on_director_review(env, head)

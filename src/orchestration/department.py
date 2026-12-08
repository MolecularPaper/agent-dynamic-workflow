"""Department roles: Manager and Planner."""

from __future__ import annotations

from src.agents.prompting import render
from src.agents.schemas import DeptPlan, FeedbackRouting, ReviewDecision, RevisedTeamProposal
from src.domain.address import (
    DIRECTOR,
    HR,
    LOG,
    leader_address,
    manager_address,
    planner_address,
    team_of,
    team_unit,
    unit_of,
)
from src.domain.envelope import SUMMARY_CHARS, Envelope, MsgType, Verdict
from src.domain.org import slugify
from src.domain.work import (
    PLAN_SCOPE,
    PROPOSAL_SCOPE,
    WORK_SCOPE,
    RunView,
    child_item,
    depth,
    is_state_event,
    leaf_id,
    parent_item,
    scope_of,
)
from src.gitops import naming
from src.orchestration.base import (
    APPROVED_COMMENTS,
    CONFLICT_REJECTED,
    RESULT_SUMMARY_CHARS,
    AgentHandler,
    history_of,
    routing_check,
)
from src.orchestration.context import RunContext
from src.orchestration.dag import join_contracts, validate_dag
from src.orchestration.division import DivisionLogic
from src.orchestration.ownership import normalize_path, ownership_problem

_NO_TEAM = team_unit("", "")  # read for a WORKER_PROPOSAL that names no team: no department and no team match it
PLANNING_RULES = (
    "Give every team assignment the `paths` it creates or changes (files, or directories that cover everything "
    "under them), inside the paths of the work order when it names any. Two teams must not share a path unless "
    "one lists the other in `depends_on`: it is then started when the other's result is merged and builds on "
    "it, instead of both editing the same files in parallel and failing to merge. State in `contracts` what the "
    "teams share: module and file names, the names and signatures of classes and functions, data formats. Every "
    "team gets the contracts verbatim and builds against them without seeing the other teams' work."
)


def _round_start(view: RunView, wi: str, head: str) -> int:
    """Where the current round of the department item ``wi`` begins in the transcript: after the last REJECT
    its Manager ``head`` received for the department result (0: the first round). A REJECT resets the
    department branch, so what teams delivered before it no longer counts as issued or approved."""
    start = 0
    for i, e in enumerate(view.envelopes):
        if (e.type == MsgType.REVIEW and e.work_item == wi and e.to == head and e.verdict == Verdict.REJECT
                and scope_of(e) == WORK_SCOPE):
            start = i + 1
    return start


def _issued_since(view: RunView, twi: str, start: int) -> bool:
    return any(e.work_item == twi and e.type == MsgType.WORK_ORDER for e in view.envelopes[start:])


def _approved_since(view: RunView, twi: str, start: int) -> bool:
    for e in reversed(view.envelopes[start:]):
        if e.work_item == twi and is_state_event(e):
            return e.type == MsgType.REVIEW and e.verdict == Verdict.APPROVE
    return False


class PlannerAgent(AgentHandler):
    async def handle(self, env: Envelope) -> None:
        if env.type == MsgType.PLAN_REQUEST or (
            env.type == MsgType.REVIEW and env.verdict in (Verdict.FEEDBACK, Verdict.REJECT)
        ):
            await self.plan(env)

    async def plan(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        me = env.to
        dept = ctx.org.department(unit_of(me))
        wi = env.work_item or ""
        order = view.last(MsgType.WORK_ORDER, work_item=wi)
        existing = {t.id: t.specialty for t in dept.teams}
        enforce = self.rt.cfg.workflow.enforces_ownership
        # HR declined a new team for this work order: the plan uses the teams the department has. Without this
        # the next plan may propose another new team, under another name, and the proposals never end.
        declined = [e.payload.get("team") for e in view.of_type(MsgType.REVIEW)
                    if e.work_item == wi and e.sender == HR and e.verdict == Verdict.REJECT and "team" in e.payload]

        async def check(plan: DeptPlan) -> str | None:
            if not plan.assignments:
                return "assign the work to at least one team"
            ids = [a.team for a in plan.assignments]
            if len(set(ids)) != len(ids):
                return "assign each team at most once (merge objectives of the same team)"
            for a in plan.assignments:
                try:
                    if slugify(a.team) != a.team:
                        return f"team id {a.team!r} must be a lowercase slug like {slugify(a.team)!r}"
                except ValueError as exc:
                    return str(exc)
                if a.team not in existing and a.new_team is None:
                    return f"team {a.team!r} does not exist; provide new_team or use one of {list(existing)}"
                if a.team not in existing and declined and existing:
                    return (f"a new team ({declined[-1]}) was declined for this work order; assign the work to "
                            f"the existing teams {list(existing)}")
            problem = validate_dag({a.team: list(a.depends_on) for a in plan.assignments})
            if not problem and enforce:
                problem = ownership_problem({a.team: (a.paths, list(a.depends_on)) for a in plan.assignments}, "team")
                if not problem and len(ids) > 1 and not plan.contracts.strip():
                    problem = ("with several teams, `contracts` must state what they share (module and file "
                               "names, names and signatures, data formats)")
            return problem

        prompt = render(f"Plan the department work order {wi}.", [
            ("Work order", order.payload if order else None),
            ("Department", {"id": dept.id, "name": dept.name, "specialty": dept.specialty}),
            ("Existing teams", existing or "none yet"),
            ("Reviewer feedback on your previous plan", env.payload if env.type == MsgType.REVIEW else None),
            ("Manager notes", env.payload.get("note") if env.type == MsgType.PLAN_REQUEST else None),
            ("Planning rules", PLANNING_RULES if enforce else None),
            ("How to inspect the code", f"read_file_at / list_files_at on ref '{ctx.work_branch}'"),
        ])
        plan, usage = await self.rt.llm(ctx, me, "planner_plan", prompt, DeptPlan, work_item=wi, check=check)
        await self.rt.send(env.run, MsgType.PLAN, me, manager_address(dept.id), work_item=wi, reply_to=env.id,
                           usage=usage, summary=plan.summary[:SUMMARY_CHARS], payload=plan.model_dump(mode="json"))


class ManagerAgent(AgentHandler):
    def __init__(self, rt):
        super().__init__(rt)
        self.division = DivisionLogic(rt)

    async def handle(self, env: Envelope) -> None:
        me = env.to
        d = depth(env.work_item) if env.work_item else 0
        match env.type:
            case MsgType.WORK_ORDER if d == 1:
                await self.division.on_work_order(env, me)
            case MsgType.WORK_ORDER:
                await self.on_work_order(env)
            case MsgType.SUBMISSION if d == 2:
                await self.division.on_submission(env, me)
            case MsgType.SUBMISSION:
                await self.on_team_submission(env)
            case MsgType.PLAN:
                await self.on_plan(env)
            case MsgType.WORKER_PROPOSAL:
                await self.on_worker_proposal(env)
            case MsgType.REVIEW if env.sender == DIRECTOR:
                await self.division.on_director_review(env, me)
            case MsgType.REVIEW if env.sender == HR and "team" in env.payload:
                await self.on_team_review(env)
            case MsgType.REVIEW if env.sender == HR and "worker" in env.payload:
                await self.forward_worker_review(env)
            case MsgType.REVIEW if d == 2:
                await self.on_superior_review(env)
            case _:
                return

    def dept_id(self, env: Envelope) -> str:
        return unit_of(env.to)

    # ------------------------------------------------------------------ planning
    async def on_work_order(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        wi = env.work_item or ""
        await self.rt.git.create_branch(naming.dept_branch(ctx.run, wi), ctx.work_branch)
        await self.rt.send(env.run, MsgType.PLAN_REQUEST, env.to, planner_address(self.dept_id(env)),
                           work_item=wi, reply_to=env.id,
                           summary=f"Plan {wi}: {env.payload.get('objective', '')}"[:SUMMARY_CHARS],
                           payload={"order": env.payload})

    async def on_plan(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        wi = env.work_item or ""
        order = view.last(MsgType.WORK_ORDER, work_item=wi)
        dept = ctx.org.department(self.dept_id(env))
        prompt = render(f"Your planner submitted a plan for {wi}. Review it.", [
            ("Work order", order.payload if order else None),
            ("Plan", env.payload),
            ("Existing teams", {t.id: t.specialty for t in dept.teams} or "none"),
        ])
        decision, usage = await self.rt.llm(ctx, env.to, "manager_review_plan", prompt, ReviewDecision, work_item=wi)
        ruling = await self.enforce_limits(env, view, wi, env.to, decision.verdict, decision.comments,
                                           scope=PLAN_SCOPE, usage=usage)
        verdict, comments = ruling.verdict, ruling.comments
        await self.rt.send(env.run, MsgType.REVIEW, env.to, env.sender, work_item=wi, reply_to=env.id,
                           usage=ruling.usage, summary=comments[:SUMMARY_CHARS],
                           payload={"verdict": verdict.value, "comments": comments, "scope": PLAN_SCOPE,
                                    "required_changes": decision.required_changes, **ruling.extra})
        if verdict == Verdict.APPROVE:
            await self.staff(ctx, env, DeptPlan.model_validate(env.payload))

    async def staff(self, ctx: RunContext, env: Envelope, plan: DeptPlan) -> None:
        dept = ctx.org.department(self.dept_id(env))
        missing = [a for a in plan.assignments if not dept.has_team(a.team)]
        for a in missing:
            rationale = a.new_team.rationale if a.new_team else ""
            await self.rt.send(env.run, MsgType.TEAM_PROPOSAL, env.to, HR, work_item=env.work_item,
                               summary=f"Create team {dept.id}/{a.team}: {rationale}"[:SUMMARY_CHARS],
                               payload={"team": a.team, "spec": a.new_team.model_dump(mode="json") if a.new_team else {},
                                        "objective": a.objective})
        if not missing:
            await self.dispatch_teams(ctx, env.to, env.work_item or "")

    async def on_team_review(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        wi = env.work_item or ""
        proposal = view.get(env.reply_to or "")
        if env.verdict == Verdict.APPROVE:
            await self.dispatch_teams(ctx, env.to, wi)
        elif env.verdict == Verdict.FEEDBACK and proposal is not None:
            prompt = render("HR gave feedback on your team creation plan. Revise it.", [
                ("Your proposal", proposal.payload), ("HR feedback", env.payload),
            ])
            revised, usage = await self.rt.llm(ctx, env.to, "manager_revise_team", prompt, RevisedTeamProposal,
                                               work_item=wi)
            await self.rt.send(env.run, MsgType.TEAM_PROPOSAL, env.to, HR, work_item=wi, reply_to=env.id, usage=usage,
                               summary=f"Revised team {revised.team}: {revised.spec.rationale}"[:SUMMARY_CHARS],
                               payload={"team": proposal.payload["team"], "spec": revised.spec.model_dump(mode="json"),
                                        "objective": proposal.payload.get("objective", "")})
        else:  # REJECT: re-plan without that team
            await self.rt.send(env.run, MsgType.PLAN_REQUEST, env.to, planner_address(self.dept_id(env)),
                               work_item=wi, reply_to=env.id,
                               summary="HR rejected a new team; re-plan with existing teams.",
                               payload={"note": f"HR rejected team {env.payload.get('team')}: "
                                                f"{env.payload.get('comments', '')}"})

    async def dispatch_teams(self, ctx: RunContext, me: str, wi: str) -> None:
        """Issue the team work orders of the approved plan that are due: not yet issued in the current round
        (``_round_start``: a REJECT of the department result begins a new one, on the reset department branch)
        and with every team they depend on approved in it. Called when the plan is approved and staffed, after
        each team approval (the teams that waited for it), and after a REJECT of the department result."""
        view = await self.rt.view(ctx.run)
        plan_env = view.latest_approved(MsgType.PLAN, wi)
        if plan_env is None:
            return
        plan = DeptPlan.model_validate(plan_env.payload)
        dept = ctx.org.department(unit_of(me))
        if any(not dept.has_team(a.team) for a in plan.assignments):
            return  # still waiting for HR
        dept_branch = naming.dept_branch(ctx.run, wi)
        start = _round_start(view, wi, me)
        rejected = view.envelopes[start - 1] if start else None
        note = f"The department result was rejected: {rejected.payload.get('comments', '')}" if rejected else None
        order = view.last(MsgType.WORK_ORDER, work_item=wi)
        contracts = join_contracts(order.payload.get("contracts") if order else None, plan.contracts)
        for a in plan.assignments:
            twi = child_item(wi, a.team)
            if _issued_since(view, twi, start):
                continue
            if any(not _approved_since(view, child_item(wi, dep), start) for dep in a.depends_on):
                continue  # issued when the teams it depends on are merged: its branch then starts from them
            branch = naming.team_branch(ctx.run, twi)
            await self.rt.git.create_branch(branch, dept_branch)
            if view.is_issued(twi):  # an earlier round's branch: restart on the department branch
                await self.rt.git.reset_branch(branch, dept_branch)
            await self.rt.send(ctx.run, MsgType.WORK_ORDER, me, leader_address(dept.id, a.team), work_item=twi,
                               branch=branch, summary=a.objective[:SUMMARY_CHARS],
                               payload={"objective": a.objective, "plan_summary": plan.summary, "note": note,
                                        "paths": [normalize_path(p) for p in a.paths], "contracts": contracts})

    # ------------------------------------------------------------------ worker proposals
    async def on_worker_proposal(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        prompt = render("A team leader wants to create a worker. Review the plan before it goes to HR.", [
            ("Proposal", env.payload), ("Team work order", (view.last(MsgType.WORK_ORDER, work_item=env.work_item)
                                                            or env).payload),
        ])
        decision, usage = await self.rt.llm(ctx, env.to, "manager_review_worker", prompt, ReviewDecision,
                                            work_item=env.work_item)
        dept_id, team_id = team_of(str(env.payload.get("team_path", _NO_TEAM)))
        dept = ctx.org.department(dept_id) if ctx.org.has_department(dept_id) else None
        staffed = bool(dept and dept.has_team(team_id) and dept.team(team_id).workers)
        ruling = await self.enforce_limits(env, view, env.work_item, env.to, decision.verdict, decision.comments,
                                           scope=PROPOSAL_SCOPE, usage=usage, needed=not staffed)
        verdict, comments, usage = ruling.verdict, ruling.comments, ruling.usage
        if verdict == Verdict.APPROVE:
            await self.rt.send(env.run, MsgType.WORKER_PROPOSAL, env.to, HR, work_item=env.work_item,
                               reply_to=env.id, usage=usage, summary=env.summary,
                               payload={**env.payload, "origin": env.id, "manager_comments": comments})
        else:
            await self.rt.send(env.run, MsgType.REVIEW, env.to, env.sender, work_item=env.work_item,
                               reply_to=env.id, usage=usage, summary=comments[:SUMMARY_CHARS],
                               payload={"verdict": verdict.value, "comments": comments, "scope": PROPOSAL_SCOPE,
                                        "worker": env.payload.get("worker")})

    async def forward_worker_review(self, env: Envelope) -> None:
        view = await self.view(env)
        origin = view.get(env.payload.get("origin") or "")
        if origin is None:
            return
        await self.rt.send(env.run, MsgType.REVIEW, env.to, origin.sender, work_item=env.work_item,
                           reply_to=origin.id, summary=f"HR: {env.summary}"[:SUMMARY_CHARS],
                           payload={**env.payload, "forwarded_by": env.to})

    # ------------------------------------------------------------------ team results
    def superior(self, ctx: RunContext, me: str) -> str:
        """Who rules when this Manager's review of a team reaches its round limit: the head of its division,
        or the Director when the Manager is that head itself (a single-department division)."""
        head = ctx.org.division_head(ctx.org.department(unit_of(me)).division)
        return DIRECTOR if head == me else head

    async def on_team_submission(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        twi = env.work_item or ""
        wi = parent_item(twi)
        dept_branch = naming.dept_branch(ctx.run, wi)
        team_branch = naming.team_branch(ctx.run, twi)
        # This result was approved before and only failed to merge (another team landed first): after its
        # synchronization it is merged at once. A second review turn takes minutes, in which the next team
        # lands and the conflict is back.
        approved = self.approved_before_conflict(view, twi, env.to)
        keep = {APPROVED_COMMENTS: approved} if approved else {}
        probe = await self.rt.git.can_merge(dept_branch, team_branch)
        if not probe.merged:
            verdict = await self.conflict_review(env, view, twi, env.to, dept_branch, probe.conflicts, extra=keep)
            if verdict == Verdict.REJECT:
                await self._redo_team(env, view, twi, team_branch, dept_branch, CONFLICT_REJECTED)
            return
        extra: dict = {}
        if approved:
            verdict, comments, usage, changes = Verdict.APPROVE, str(approved), None, []
        else:
            order = view.last(MsgType.WORK_ORDER, work_item=twi)
            inspect = f"view_diff(base='{dept_branch}', head='{team_branch}')"
            prompt = render(f"Team result for {twi}. Review it before it is merged into the department branch.", [
                ("Team work order", order.payload if order else None),
                ("Submission", env.payload),
                ("How to inspect", inspect),
                ("History", history_of(view, twi)),
            ])
            decision, usage = await self.rt.llm(ctx, env.to, "manager_review_team", prompt, ReviewDecision,
                                                work_item=twi)
            ruling = await self.enforce_limits(env, view, twi, env.to, decision.verdict, decision.comments,
                                               usage=usage, superior=self.superior(ctx, env.to),
                                               required_changes=decision.required_changes, inspect=inspect)
            verdict, comments, usage, changes = ruling.verdict, ruling.comments, ruling.usage, decision.required_changes
            extra = ruling.extra
        merge_commit = None
        if verdict == Verdict.APPROVE:
            result = await self.rt.git.merge(dept_branch, team_branch, f"Merge {twi} into department")
            if not result.merged:  # raced with another team's merge: send the leader down the sync path
                verdict = await self.conflict_review(env, view, twi, env.to, dept_branch, result.conflicts,
                                                     comments=f"merge conflict in {result.conflicts}",
                                                     extra={"required_changes": changes,
                                                            APPROVED_COMMENTS: comments, **extra},
                                                     usage=usage)
                if verdict == Verdict.REJECT:
                    await self._redo_team(env, view, twi, team_branch, dept_branch, CONFLICT_REJECTED)
                return
            merge_commit = result.commit
        payload = {"verdict": verdict.value, "comments": comments, "required_changes": changes, **extra}
        await self.rt.send(env.run, MsgType.REVIEW, env.to, env.sender, work_item=twi, reply_to=env.id, usage=usage,
                           summary=comments[:SUMMARY_CHARS], payload=payload)
        if verdict == Verdict.APPROVE:
            await self.rt.send(env.run, MsgType.MERGE_NOTICE, env.to, LOG, work_item=twi, branch=dept_branch,
                               payload={"source": team_branch, "target": dept_branch, "commit": merge_commit})
            await self.dispatch_teams(ctx, env.to, wi)  # the teams that waited for this one
            await self.maybe_submit(ctx, env.to, wi)
        elif verdict == Verdict.REJECT:
            await self._redo_team(env, view, twi, team_branch, dept_branch, comments)

    async def _redo_team(self, env: Envelope, view: RunView, twi: str, team_branch: str, dept_branch: str,
                         reason: str) -> None:
        """After a REJECT of a team result: the team branch restarts from the department branch and the
        Leader gets the work order again with the rejection noted."""
        order = view.last(MsgType.WORK_ORDER, work_item=twi)
        await self.rt.git.reset_branch(team_branch, dept_branch)
        await self.rt.send(env.run, MsgType.WORK_ORDER, env.to, env.sender, work_item=twi, branch=team_branch,
                           summary=f"Redo: {reason}"[:SUMMARY_CHARS],
                           payload={**(order.payload if order else {}), "note": f"Previous result rejected: {reason}"})

    async def maybe_submit(self, ctx: RunContext, me: str, wi: str) -> None:
        view = await self.rt.view(ctx.run)
        plan = view.latest_approved(MsgType.PLAN, wi)
        planned = [child_item(wi, a["team"]) for a in plan.payload.get("assignments", [])] if plan else []
        teams = planned or view.children(wi)
        start = _round_start(view, wi, me)
        # every team of the plan delivered in the current round (one that waits for another is not issued yet)
        if not teams or not all(_approved_since(view, t, start) for t in teams) or not view.open_for_submission(wi):
            return
        order = view.last(MsgType.WORK_ORDER, work_item=wi)
        head = order.sender if order else me
        summaries = [e.payload.get("summary", e.summary) for t in teams
                     for e in [view.last(MsgType.SUBMISSION, work_item=t)] if e is not None]
        await self.rt.send(ctx.run, MsgType.SUBMISSION, me, head, work_item=wi,
                           branch=naming.dept_branch(ctx.run, wi), summary=f"Department result for {wi}",
                           payload={"summary": "\n".join(summaries)[:RESULT_SUMMARY_CHARS], "teams": teams})

    # ------------------------------------------------------------------ feedback from the division
    async def on_superior_review(self, env: Envelope) -> None:
        if env.verdict not in (Verdict.FEEDBACK, Verdict.REJECT):
            return
        ctx = await self.ctx(env)
        view = await self.view(env)
        wi = env.work_item or ""
        dept = ctx.org.department(self.dept_id(env))
        teams = [leaf_id(t) for t in view.children(wi)]
        if env.verdict == Verdict.REJECT:
            await self.rt.git.reset_branch(naming.dept_branch(ctx.run, wi), ctx.work_branch)
            await self.dispatch_teams(ctx, env.to, wi)  # this REJECT began a new round: every team is due again
            return
        conflict = env.payload.get("conflict")
        if conflict:
            targets = [{"child": teams[0], "instructions": "Merge conflict with an upper branch; resolve it.",
                        "conflict": conflict}]
            usage = None
        elif len(teams) == 1:
            targets = [{"child": teams[0], "instructions": env.payload.get("comments", "")}]
            usage = None
        else:
            prompt = render(f"Your superior gave feedback on {wi}. Route it to the teams that must act.", [
                ("Feedback", env.payload), ("Teams", {t: dept.team(t).specialty for t in teams}),
            ])
            routing, usage = await self.rt.llm(ctx, env.to, "manager_route_feedback", prompt, FeedbackRouting,
                                               work_item=wi, check=routing_check(teams, "teams"))
            targets = [t.model_dump() for t in routing.targets]
        for t in targets:
            payload = {"verdict": Verdict.FEEDBACK.value, "comments": t["instructions"]}
            if t.get("conflict"):
                payload["conflict"] = t["conflict"]
            await self.rt.send(env.run, MsgType.REVIEW, env.to, leader_address(dept.id, t['child']),
                               work_item=child_item(wi, t['child']), reply_to=env.id, usage=usage,
                               summary=t["instructions"][:SUMMARY_CHARS], payload=payload)
            usage = None

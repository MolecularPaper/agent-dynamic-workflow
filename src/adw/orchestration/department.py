"""Department roles: Manager and Planner."""

from __future__ import annotations

from adw.agents.prompting import render
from adw.agents.schemas import DeptPlan, FeedbackRouting, ReviewDecision, RevisedTeamProposal
from adw.domain.envelope import Envelope, MsgType, Verdict
from adw.domain.org import slugify
from adw.domain.work import RunView, depth
from adw.gitops import naming
from adw.orchestration.base import CONFLICT_REJECTED, AgentHandler, history_of, routing_check
from adw.orchestration.context import RunContext
from adw.orchestration.division import DivisionLogic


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
        dept = ctx.org.department(me.split(":", 1)[1])
        wi = env.work_item or ""
        order = view.last(MsgType.WORK_ORDER, work_item=wi)
        existing = {t.id: t.specialty for t in dept.teams}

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
            return None

        prompt = render(f"Plan the department work order {wi}.", [
            ("Work order", order.payload if order else None),
            ("Department", {"id": dept.id, "name": dept.name, "specialty": dept.specialty}),
            ("Existing teams", existing or "none yet"),
            ("Reviewer feedback on your previous plan", env.payload if env.type == MsgType.REVIEW else None),
            ("Manager notes", env.payload.get("note") if env.type == MsgType.PLAN_REQUEST else None),
            ("How to inspect the code", f"read_file_at / list_files_at on ref '{ctx.work_branch}'"),
        ])
        plan, usage = await self.rt.llm(ctx, me, "planner_plan", prompt, DeptPlan, work_item=wi, check=check)
        await self.rt.send(env.run, MsgType.PLAN, me, f"mgr:{dept.id}", work_item=wi, reply_to=env.id, usage=usage,
                           summary=plan.summary[:1500], payload=plan.model_dump(mode="json"))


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
            case MsgType.REVIEW if env.sender == "director":
                await self.division.on_director_review(env, me)
            case MsgType.REVIEW if env.sender == "hr" and "team" in env.payload:
                await self.on_team_review(env)
            case MsgType.REVIEW if env.sender == "hr" and "worker" in env.payload:
                await self.forward_worker_review(env)
            case MsgType.REVIEW if d == 2:
                await self.on_superior_review(env)
            case _:
                return

    def dept_id(self, env: Envelope) -> str:
        return env.to.split(":", 1)[1]

    # ------------------------------------------------------------------ planning
    async def on_work_order(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        wi = env.work_item or ""
        await self.rt.git.create_branch(naming.dept_branch(ctx.run, wi), ctx.work_branch)
        await self.rt.send(env.run, MsgType.PLAN_REQUEST, env.to, f"pln:{self.dept_id(env)}", work_item=wi,
                           reply_to=env.id, summary=f"Plan {wi}: {env.payload.get('objective', '')}"[:1500],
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
        verdict, comments = await self.enforce_limits(env, view, wi, env.to, decision.verdict, decision.comments,
                                                      scope="plan")
        await self.rt.send(env.run, MsgType.REVIEW, env.to, env.sender, work_item=wi, reply_to=env.id, usage=usage,
                           summary=comments[:1500],
                           payload={"verdict": verdict.value, "comments": comments, "scope": "plan",
                                    "required_changes": decision.required_changes})
        if verdict == Verdict.APPROVE:
            await self.staff(ctx, env, DeptPlan.model_validate(env.payload))

    async def staff(self, ctx: RunContext, env: Envelope, plan: DeptPlan) -> None:
        dept = ctx.org.department(self.dept_id(env))
        missing = [a for a in plan.assignments if not dept.has_team(a.team)]
        for a in missing:
            await self.rt.send(env.run, MsgType.TEAM_PROPOSAL, env.to, "hr", work_item=env.work_item,
                               summary=f"Create team {dept.id}/{a.team}: {a.new_team.rationale if a.new_team else ''}"[:1500],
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
            await self.rt.send(env.run, MsgType.TEAM_PROPOSAL, env.to, "hr", work_item=wi, reply_to=env.id,
                               usage=usage, summary=f"Revised team {revised.team}: {revised.spec.rationale}"[:1500],
                               payload={"team": proposal.payload["team"], "spec": revised.spec.model_dump(mode="json"),
                                        "objective": proposal.payload.get("objective", "")})
        else:  # REJECT: re-plan without that team
            await self.rt.send(env.run, MsgType.PLAN_REQUEST, env.to, f"pln:{self.dept_id(env)}", work_item=wi,
                               reply_to=env.id, summary="HR rejected a new team; re-plan with existing teams.",
                               payload={"note": f"HR rejected team {env.payload.get('team')}: "
                                                f"{env.payload.get('comments', '')}"})

    async def dispatch_teams(self, ctx: RunContext, me: str, wi: str, force: bool = False,
                             note: str | None = None) -> None:
        view = await self.rt.view(ctx.run)
        plan_env = view.latest_approved(MsgType.PLAN, wi)
        if plan_env is None:
            return
        plan = DeptPlan.model_validate(plan_env.payload)
        dept = ctx.org.department(me.split(":", 1)[1])
        if any(not dept.has_team(a.team) for a in plan.assignments):
            return  # still waiting for HR
        dept_branch = naming.dept_branch(ctx.run, wi)
        for a in plan.assignments:
            twi = f"{wi}/{a.team}"
            if view.is_issued(twi) and not force:
                continue
            branch = naming.team_branch(ctx.run, twi)
            await self.rt.git.create_branch(branch, dept_branch)
            if force:
                await self.rt.git.reset_branch(branch, dept_branch)
            await self.rt.send(ctx.run, MsgType.WORK_ORDER, me, f"ldr:{dept.id}/{a.team}", work_item=twi,
                               branch=branch, summary=a.objective[:1500],
                               payload={"objective": a.objective, "plan_summary": plan.summary, "note": note})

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
        verdict, comments = await self.enforce_limits(env, view, env.work_item, env.to, decision.verdict,
                                                      decision.comments, scope="proposal")
        if verdict == Verdict.APPROVE:
            await self.rt.send(env.run, MsgType.WORKER_PROPOSAL, env.to, "hr", work_item=env.work_item,
                               reply_to=env.id, usage=usage, summary=env.summary,
                               payload={**env.payload, "origin": env.id, "manager_comments": comments})
        else:
            await self.rt.send(env.run, MsgType.REVIEW, env.to, env.sender, work_item=env.work_item,
                               reply_to=env.id, usage=usage, summary=comments[:1500],
                               payload={"verdict": verdict.value, "comments": comments, "scope": "proposal",
                                        "worker": env.payload.get("worker")})

    async def forward_worker_review(self, env: Envelope) -> None:
        view = await self.view(env)
        origin = view.get(env.payload.get("origin") or "")
        if origin is None:
            return
        await self.rt.send(env.run, MsgType.REVIEW, env.to, origin.sender, work_item=env.work_item,
                           reply_to=origin.id, summary=f"HR: {env.summary}"[:1500],
                           payload={**env.payload, "forwarded_by": env.to})

    # ------------------------------------------------------------------ team results
    async def on_team_submission(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        twi = env.work_item or ""
        wi = twi.rsplit("/", 1)[0]
        dept_branch = naming.dept_branch(ctx.run, wi)
        team_branch = naming.team_branch(ctx.run, twi)
        probe = await self.rt.git.can_merge(dept_branch, team_branch)
        if not probe.merged:
            verdict = await self.conflict_review(env, view, twi, env.to, dept_branch, probe.conflicts)
            if verdict == Verdict.REJECT:
                await self._redo_team(env, view, twi, team_branch, dept_branch, CONFLICT_REJECTED)
            return
        order = view.last(MsgType.WORK_ORDER, work_item=twi)
        prompt = render(f"Team result for {twi}. Review it before it is merged into the department branch.", [
            ("Team work order", order.payload if order else None),
            ("Submission", env.payload),
            ("How to inspect", f"view_diff(base='{dept_branch}', head='{team_branch}')"),
            ("History", history_of(view, twi)),
        ])
        decision, usage = await self.rt.llm(ctx, env.to, "manager_review_team", prompt, ReviewDecision,
                                            work_item=twi)
        verdict, comments = await self.enforce_limits(env, view, twi, env.to, decision.verdict, decision.comments)
        merge_commit = None
        if verdict == Verdict.APPROVE:
            result = await self.rt.git.merge(dept_branch, team_branch, f"Merge {twi} into department")
            if not result.merged:  # raced with another team's merge: send the leader down the sync path
                verdict = await self.conflict_review(env, view, twi, env.to, dept_branch, result.conflicts,
                                                     comments=f"merge conflict in {result.conflicts}",
                                                     extra={"required_changes": decision.required_changes},
                                                     usage=usage)
                if verdict == Verdict.REJECT:
                    await self._redo_team(env, view, twi, team_branch, dept_branch, CONFLICT_REJECTED)
                return
            merge_commit = result.commit
        payload = {"verdict": verdict.value, "comments": comments, "required_changes": decision.required_changes}
        await self.rt.send(env.run, MsgType.REVIEW, env.to, env.sender, work_item=twi, reply_to=env.id, usage=usage,
                           summary=comments[:1500], payload=payload)
        if verdict == Verdict.APPROVE:
            await self.rt.send(env.run, MsgType.MERGE_NOTICE, env.to, "log", work_item=twi, branch=dept_branch,
                               payload={"source": team_branch, "target": dept_branch, "commit": merge_commit})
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
                           summary=f"Redo: {reason}"[:1500],
                           payload={**(order.payload if order else {}), "note": f"Previous result rejected: {reason}"})

    async def maybe_submit(self, ctx: RunContext, me: str, wi: str) -> None:
        view = await self.rt.view(ctx.run)
        teams = view.children(wi)
        if not teams or not all(view.is_approved(t) for t in teams) or not view.open_for_submission(wi):
            return
        order = view.last(MsgType.WORK_ORDER, work_item=wi)
        head = order.sender if order else me
        summaries = [e.payload.get("summary", e.summary) for t in teams
                     for e in [view.last(MsgType.SUBMISSION, work_item=t)] if e is not None]
        await self.rt.send(ctx.run, MsgType.SUBMISSION, me, head, work_item=wi,
                           branch=naming.dept_branch(ctx.run, wi), summary=f"Department result for {wi}",
                           payload={"summary": "\n".join(summaries)[:4000], "teams": teams})

    # ------------------------------------------------------------------ feedback from the division
    async def on_superior_review(self, env: Envelope) -> None:
        if env.verdict not in (Verdict.FEEDBACK, Verdict.REJECT):
            return
        ctx = await self.ctx(env)
        view = await self.view(env)
        wi = env.work_item or ""
        dept = ctx.org.department(self.dept_id(env))
        teams = [t.split("/")[-1] for t in view.children(wi)]
        if env.verdict == Verdict.REJECT:
            await self.rt.git.reset_branch(naming.dept_branch(ctx.run, wi), ctx.work_branch)
            await self.dispatch_teams(ctx, env.to, wi, force=True,
                                      note=f"The department result was rejected: {env.payload.get('comments', '')}")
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
            await self.rt.send(env.run, MsgType.REVIEW, env.to, f"ldr:{dept.id}/{t['child']}",
                               work_item=f"{wi}/{t['child']}", reply_to=env.id, usage=usage,
                               summary=t["instructions"][:1500], payload=payload)
            usage = None

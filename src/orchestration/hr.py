"""HR: organization assessment, team/worker creation reviews, and Division role for HR departments."""

from __future__ import annotations

from src.agents.prompting import render
from src.agents.schemas import NewTeamSpec, NewWorkerSpec, OrgAssessment, ReviewDecision
from src.domain.address import DIRECTOR, HR, team_of, unit_of
from src.domain.envelope import SUMMARY_CHARS, Envelope, MsgType, Usage, Verdict
from src.domain.work import PROPOSAL_SCOPE
from src.orchestration.base import AgentHandler
from src.orchestration.division import DivisionLogic

ME = HR


class HRAgent(AgentHandler):
    def __init__(self, rt):
        super().__init__(rt)
        self.division = DivisionLogic(rt)

    async def handle(self, env: Envelope) -> None:
        match env.type:
            case MsgType.ORG_ASSESS_REQUEST:
                await self.assess(env, feedback=None)
            case MsgType.REVIEW if env.sender == DIRECTOR and env.work_item is None:
                await self.on_org_review(env)
            case MsgType.REVIEW if env.sender == DIRECTOR:
                await self.division.on_director_review(env, ME)
            case MsgType.TEAM_PROPOSAL:
                await self.on_team_proposal(env)
            case MsgType.WORKER_PROPOSAL:
                await self.on_worker_proposal(env)
            case MsgType.WORK_ORDER:
                await self.division.on_work_order(env, ME)
            case MsgType.SUBMISSION:
                await self.division.on_submission(env, ME)
            case _:
                return

    # ------------------------------------------------------------------ organization assessment
    async def assess(self, env: Envelope, feedback: dict | None) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        request = view.last(MsgType.ORG_ASSESS_REQUEST)
        previous = view.last(MsgType.ORG_PROPOSAL)
        prompt = render("Check whether the organization can carry out the directive.", [
            ("Directive analysis", request.payload.get("analysis") if request else None),
            ("Current organization", ctx.org.summary()),
            ("Your previous proposal", previous.payload if (previous and feedback) else None),
            ("Director feedback on your previous proposal", feedback),
            ("Instructions", "Set sufficient=true and no changes when the existing departments cover the needed "
                             "capabilities. Otherwise propose the minimal changes with a rationale each. "
                             f"Existing division ids: {[d.id for d in ctx.org.divisions]}."),
        ])
        result, usage = await self.rt.llm(ctx, ME, "hr_assess", prompt, OrgAssessment)
        if result.sufficient or not result.changes:
            await self.rt.send(env.run, MsgType.ORG_ASSESSMENT, ME, DIRECTOR, reply_to=env.id, usage=usage,
                               summary=result.rationale[:SUMMARY_CHARS],
                               payload={"sufficient": True, "changed": False,
                                        "rationale": result.rationale})
            return
        changes = "; ".join(f"{c.action} {c.id}: {c.rationale}" for c in result.changes)
        await self.rt.send(env.run, MsgType.ORG_PROPOSAL, ME, DIRECTOR, reply_to=env.id, usage=usage,
                           summary=changes[:SUMMARY_CHARS],
                           payload=result.model_dump(mode="json"))

    async def on_org_review(self, env: Envelope) -> None:
        if env.verdict == Verdict.APPROVE:
            ctx = await self.ctx(env)
            await self.rt.send(env.run, MsgType.ORG_ASSESSMENT, ME, DIRECTOR, reply_to=env.id,
                               summary="Organization updated as approved.",
                               payload={"sufficient": True, "changed": True, "organization": ctx.org.summary()})
            return
        await self.assess(env, feedback=env.payload)

    # ------------------------------------------------------------------ team / worker creation
    async def _review_creation(self, env: Envelope, kind: str, spec_text: dict, needed: bool
                               ) -> tuple[Verdict, str, Usage | None]:
        """``needed``: nobody can do the work without what is proposed (see ``enforce_limits``)."""
        ctx = await self.ctx(env)
        view = await self.view(env)
        prompt = render(f"A {kind} creation plan was submitted. Review it.", [
            ("Proposal", spec_text),
            ("Current organization", ctx.org.summary()),
            ("Instructions", "APPROVE when no existing team/worker fits and the specialty is well defined. "
                             "FEEDBACK for fixable issues, REJECT when the entity should not exist."),
        ])
        decision, usage = await self.rt.llm(ctx, ME, f"hr_review_{kind}", prompt, ReviewDecision,
                                            work_item=env.work_item)
        ruling = await self.enforce_limits(env, view, env.work_item, ME, decision.verdict, decision.comments,
                                           scope=PROPOSAL_SCOPE, escalate_to=DIRECTOR, usage=usage,
                                           needed=needed)
        return ruling.verdict, ruling.comments, ruling.usage

    async def on_team_proposal(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        dept_id = unit_of(env.sender)
        team_id = env.payload["team"]
        spec = NewTeamSpec.model_validate(env.payload["spec"])
        verdict, comments, usage = await self._review_creation(env, "team", env.payload,
                                                               needed=not ctx.org.department(dept_id).teams)
        if verdict == Verdict.APPROVE and not ctx.org.department(dept_id).has_team(team_id):
            try:
                await self.rt.apply_org(
                    ctx, lambda org: org.add_team(dept_id, team_id, spec.name, spec.specialty, spec.leader_requirement),
                    f"team {dept_id}/{team_id} created",
                )
            except (ValueError, KeyError) as exc:
                verdict, comments = Verdict.FEEDBACK, f"cannot create the team: {exc}"
        await self.rt.send(env.run, MsgType.REVIEW, ME, env.sender, work_item=env.work_item, reply_to=env.id,
                           usage=usage, summary=comments[:SUMMARY_CHARS],
                           payload={"verdict": verdict.value, "comments": comments, "scope": PROPOSAL_SCOPE,
                                    "team": team_id})

    async def on_worker_proposal(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        dept_id, team_id = team_of(env.payload["team_path"])
        worker_id = env.payload["worker"]
        spec = NewWorkerSpec.model_validate(env.payload["spec"])
        team = ctx.org.department(dept_id).team(team_id)
        verdict, comments, usage = await self._review_creation(env, "worker", env.payload, needed=not team.workers)
        if verdict == Verdict.APPROVE and not any(w.id == worker_id for w in team.workers):
            try:
                await self.rt.apply_org(
                    ctx, lambda org: org.add_worker(dept_id, team_id, worker_id, spec.name, spec.persona,
                                                    spec.requirement),
                    f"worker {dept_id}/{team_id}/{worker_id} created",
                )
            except (ValueError, KeyError) as exc:
                verdict, comments = Verdict.FEEDBACK, f"cannot create the worker: {exc}"
        await self.rt.send(env.run, MsgType.REVIEW, ME, env.sender, work_item=env.work_item, reply_to=env.id,
                           usage=usage, summary=comments[:SUMMARY_CHARS],
                           payload={"verdict": verdict.value, "comments": comments, "scope": PROPOSAL_SCOPE,
                                    "worker": worker_id, "origin": env.payload.get("origin")})


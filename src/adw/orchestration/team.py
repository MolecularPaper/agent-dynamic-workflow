"""Team roles: Leader and Worker."""

from __future__ import annotations

from adw.agents.prompting import render
from adw.agents.schemas import ReviewDecision, RevisedWorkerProposal, TeamPlan, WorkerResult
from adw.domain.envelope import Envelope, MsgType, Verdict
from adw.domain.org import RUNTIME_OWNED_PATHS, slugify
from adw.gitops import naming
from adw.gitops.service import GitService
from adw.orchestration.base import AgentHandler, history_of
from adw.orchestration.context import RunContext


def team_path(address: str) -> tuple[str, str]:
    dept, team = address.split(":", 1)[1].split("/")[:2]
    return dept, team


class LeaderAgent(AgentHandler):
    async def handle(self, env: Envelope) -> None:
        scope = env.payload.get("scope", "work")
        match env.type:
            case MsgType.WORK_ORDER:
                await self.decompose(env, note=env.payload.get("note"))
            case MsgType.SUBMISSION:
                await self.on_worker_submission(env)
            case MsgType.REVIEW if scope == "proposal":
                await self.on_proposal_review(env)
            case MsgType.REVIEW if env.verdict == Verdict.FEEDBACK:
                await self.on_superior_feedback(env)
            case _:
                return  # APPROVE needs no action; REJECT is followed by a new WORK_ORDER

    # ------------------------------------------------------------------ planning
    async def decompose(self, env: Envelope, note: str | None = None, feedback: dict | None = None) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        dept_id, team_id = team_path(env.to)
        team = ctx.org.department(dept_id).team(team_id)
        twi = env.work_item or ""
        order = view.last(MsgType.WORK_ORDER, work_item=twi)
        workers = {w.id: w.persona[:300] or w.name for w in team.workers}

        async def check(plan: TeamPlan) -> str | None:
            if not plan.tasks:
                return "create at least one task"
            for t in plan.tasks:
                try:
                    if slugify(t.worker) != t.worker:
                        return f"worker id {t.worker!r} must be a lowercase slug like {slugify(t.worker)!r}"
                except ValueError as exc:
                    return str(exc)
                if t.worker not in workers and t.new_worker is None:
                    return f"worker {t.worker!r} does not exist; provide new_worker or use one of {list(workers)}"
            return None

        branch = naming.team_branch(ctx.run, twi)
        prompt = render(f"Split the team work order {twi} into worker tasks.", [
            ("Team work order", order.payload if order else env.payload),
            ("Team", {"id": team.id, "specialty": team.specialty}),
            ("Existing workers", workers or "none yet"),
            ("Feedback to address (create tasks that fix it)", feedback),
            ("Note", note),
            ("Tasks already done", history_of(view, twi, (MsgType.SUBMISSION,))),
            ("How to inspect the code", f"read_file_at / list_files_at / grep_at on ref '{branch}'"),
        ])
        plan, usage = await self.rt.llm(ctx, env.to, "leader_decompose", prompt, TeamPlan, work_item=twi, check=check)
        existing = [c for c in view.children(twi)]
        start = len(existing) + 1
        tasks = [{"id": f"K{start + i}", "worker": t.worker, "instructions": t.instructions,
                  "new_worker": t.new_worker.model_dump(mode="json") if t.new_worker else None}
                 for i, t in enumerate(plan.tasks)]
        await self.rt.send(env.run, MsgType.TEAM_PLAN, env.to, "log", work_item=twi, reply_to=env.id, usage=usage,
                           summary=f"{len(tasks)} tasks", payload={"tasks": tasks})
        proposed: set[str] = set()
        for t in tasks:
            if t["worker"] not in workers and t["worker"] not in proposed:
                proposed.add(t["worker"])
                await self.rt.send(env.run, MsgType.WORKER_PROPOSAL, env.to, f"mgr:{dept_id}", work_item=twi,
                                   summary=f"Create worker {t['worker']}: {t['new_worker']['rationale']}"[:1500],
                                   payload={"worker": t["worker"], "spec": t["new_worker"],
                                            "team_path": f"{dept_id}/{team_id}"})
        if not proposed:
            await self.dispatch_tasks(ctx, env.to, twi)

    async def on_proposal_review(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        twi = env.work_item or ""
        if env.verdict == Verdict.APPROVE:
            if env.payload.get("forwarded_by"):  # final approval (HR) relayed by the manager
                await self.dispatch_tasks(ctx, env.to, twi)
            return
        proposal = view.get(env.reply_to or "")
        if env.verdict == Verdict.FEEDBACK and proposal is not None:
            prompt = render("Your worker creation plan received feedback. Revise it.", [
                ("Your proposal", proposal.payload), ("Feedback", env.payload),
            ])
            revised, usage = await self.rt.llm(ctx, env.to, "leader_revise_worker", prompt, RevisedWorkerProposal,
                                               work_item=twi)
            dept_id, team_id = team_path(env.to)
            await self.rt.send(env.run, MsgType.WORKER_PROPOSAL, env.to, f"mgr:{dept_id}", work_item=twi,
                               reply_to=env.id, usage=usage,
                               summary=f"Revised worker {proposal.payload['worker']}: {revised.spec.rationale}"[:1500],
                               payload={"worker": proposal.payload["worker"], "spec": revised.spec.model_dump(mode="json"),
                                        "team_path": f"{dept_id}/{team_id}"})
        else:
            order = view.last(MsgType.WORK_ORDER, work_item=twi)
            await self.decompose(order or env, note=f"Worker {env.payload.get('worker')} was rejected: "
                                                    f"{env.payload.get('comments', '')}. Use existing workers.")

    async def dispatch_tasks(self, ctx: RunContext, me: str, twi: str) -> None:
        view = await self.rt.view(ctx.run)
        plan = view.last(MsgType.TEAM_PLAN, work_item=twi)
        if plan is None:
            return
        dept_id, team_id = team_path(me)
        team = ctx.org.department(dept_id).team(team_id)
        known = {w.id for w in team.workers}
        tasks = plan.payload.get("tasks", [])
        if any(t["worker"] not in known for t in tasks):
            return  # waiting for HR
        team_branch = naming.team_branch(ctx.run, twi)
        for t in tasks:
            kwi = f"{twi}/{t['id']}"
            if view.is_issued(kwi):
                continue
            branch = naming.worker_branch(ctx.run, kwi, t["worker"])
            await self.rt.git.create_branch(branch, team_branch)
            await self.rt.git.ensure_worktree(branch)
            await self.rt.send(ctx.run, MsgType.TASK, me, f"wkr:{dept_id}/{team_id}/{t['worker']}", work_item=kwi,
                               branch=branch, summary=t["instructions"][:1500],
                               payload={"instructions": t["instructions"], "kind": "work"})

    # ------------------------------------------------------------------ worker results
    async def on_worker_submission(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        kwi = env.work_item or ""
        twi = kwi.rsplit("/", 1)[0]
        team_branch = naming.team_branch(ctx.run, twi)
        worker_branch = env.branch or ""
        task = view.last(MsgType.TASK, work_item=kwi)
        prompt = render(f"Worker result for task {kwi}. Review it.", [
            ("Task", task.payload if task else None),
            ("Submission", env.payload),
            ("Unfinished work", "The worker ran out of steps and did not finish or verify this. Judge the branch "
                                "as it is: APPROVE only if the diff already satisfies the task; otherwise FEEDBACK "
                                "with the exact remaining steps (the worker continues from this branch), split "
                                "small, or REJECT to restart." if env.payload.get("outcome") == "incomplete" else None),
            ("How to inspect", f"view_diff(base='{team_branch}', head='{worker_branch}')"),
            ("History", history_of(view, kwi)),
        ])
        decision, usage = await self.rt.llm(ctx, env.to, "leader_review", prompt, ReviewDecision, work_item=kwi)
        verdict, comments = await self.enforce_limits(env, view, kwi, env.to, decision.verdict, decision.comments)
        if verdict == Verdict.APPROVE:
            merged = await self._merge_worker(ctx, env, kwi, team_branch, worker_branch)
            if not merged:
                return
        await self.rt.send(env.run, MsgType.REVIEW, env.to, env.sender, work_item=kwi, reply_to=env.id, usage=usage,
                           summary=comments[:1500],
                           payload={"verdict": verdict.value, "comments": comments,
                                    "required_changes": decision.required_changes})
        if verdict == Verdict.REJECT:
            await self.rt.git.reset_branch(worker_branch, team_branch)
            await self.rt.send(env.run, MsgType.TASK, env.to, env.sender, work_item=kwi, branch=worker_branch,
                               summary=f"Redo from scratch: {comments}"[:1500],
                               payload={**(task.payload if task else {}), "kind": "work",
                                        "note": f"Your previous attempt was rejected: {comments}"})
        elif verdict == Verdict.APPROVE:
            await self.maybe_submit(ctx, env.to, twi)

    async def _merge_worker(self, ctx: RunContext, env: Envelope, kwi: str, team_branch: str,
                            worker_branch: str, retried: bool = False) -> bool:
        result = await self.rt.git.merge(team_branch, worker_branch, f"Merge {kwi} into team")
        if result.merged:
            await self.rt.send(env.run, MsgType.MERGE_NOTICE, env.to, "log", work_item=kwi, branch=team_branch,
                               payload={"source": worker_branch, "target": team_branch, "commit": result.commit})
            return True
        worktree = await self.rt.git.ensure_worktree(worker_branch)
        conflicts = await self.rt.git.merge_into_worktree(worktree, team_branch, f"adw {env.sender}")
        if not conflicts:  # git resolved it inside the worktree; retry once
            if retried:
                raise RuntimeError(f"merging {worker_branch} into {team_branch} keeps failing without conflicts")
            return await self._merge_worker(ctx, env, kwi, team_branch, worker_branch, retried=True)
        await self.rt.send(env.run, MsgType.TASK, env.to, env.sender, work_item=kwi, branch=worker_branch,
                           summary=f"Approved, but it conflicts with the team branch in {conflicts}. Resolve them.",
                           payload={"kind": "conflict", "conflicts": conflicts,
                                    "instructions": "Resolve the merge conflicts in the listed files, keeping the "
                                                    "intent of both sides. Remove all conflict markers."})
        return False

    async def maybe_submit(self, ctx: RunContext, me: str, twi: str) -> None:
        view = await self.rt.view(ctx.run)
        tasks = view.children(twi)
        if not tasks or not all(view.is_approved(t) for t in tasks) or not view.open_for_submission(twi):
            return
        order = view.last(MsgType.WORK_ORDER, work_item=twi)
        summaries = [f"{t}: {e.payload.get('summary', '')}" for t in tasks
                     for e in [view.last(MsgType.SUBMISSION, work_item=t)] if e is not None]
        await self.rt.send(ctx.run, MsgType.SUBMISSION, me, order.sender if order else f"mgr:{team_path(me)[0]}",
                           work_item=twi, branch=naming.team_branch(ctx.run, twi),
                           summary=f"Team result for {twi}", payload={"summary": "\n".join(summaries)[:4000]})

    # ------------------------------------------------------------------ feedback from the manager
    async def on_superior_feedback(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        twi = env.work_item or ""
        conflict = env.payload.get("conflict")
        if not conflict:
            await self.decompose(env, feedback=env.payload)
            return
        dept_id, team_id = team_path(env.to)
        team = ctx.org.department(dept_id).team(team_id)
        worker = team.workers[0].id
        sid = f"S{sum(1 for c in view.children(twi) if c.rsplit('/', 1)[1].startswith('S')) + 1}"
        kwi = f"{twi}/{sid}"
        branch = naming.worker_branch(ctx.run, kwi, worker)
        await self.rt.git.create_branch(branch, naming.team_branch(ctx.run, twi))
        worktree = await self.rt.git.ensure_worktree(branch)
        conflicts = await self.rt.git.merge_into_worktree(worktree, conflict["sync_ref"], f"adw wkr:{dept_id}/{team_id}/{worker}")
        await self.rt.send(env.run, MsgType.TASK, env.to, f"wkr:{dept_id}/{team_id}/{worker}", work_item=kwi,
                           branch=branch, reply_to=env.id,
                           summary=f"Synchronize with {conflict['sync_ref']}; conflicts: {conflicts or 'none'}"[:1500],
                           payload={"kind": "sync", "conflicts": conflicts,
                                    "instructions": "The upper branch was merged into your branch. Resolve every "
                                                    "conflict marker in the listed files (if any), keeping both "
                                                    "sides' intent, then submit."})


class WorkerAgent(AgentHandler):
    async def handle(self, env: Envelope) -> None:
        if env.type == MsgType.TASK or (
            env.type == MsgType.REVIEW and env.verdict == Verdict.FEEDBACK and env.payload.get("scope", "work") == "work"
        ):
            await self.execute(env)

    async def execute(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        kwi = env.work_item or ""
        task = view.last(MsgType.TASK, work_item=kwi) or env
        worker_id = env.to.split("/")[-1]
        branch = env.branch or task.branch or naming.worker_branch(ctx.run, kwi, worker_id)
        worktree = await self.rt.git.ensure_worktree(branch)
        conflicts = task.payload.get("conflicts", []) if task.payload.get("kind") in ("conflict", "sync") else []

        async def check(_: WorkerResult) -> str | None:
            left = GitService.files_with_markers(worktree, conflicts)
            return f"conflict markers remain in {left}" if left else None

        prompt = render(f"Task {kwi}.", [
            ("Instructions", task.payload.get("instructions", task.summary)),
            ("Note", task.payload.get("note")),
            ("Files with merge conflicts", conflicts),
            ("Review feedback to address", env.payload if env.type == MsgType.REVIEW else None),
            ("Previous rounds", history_of(view, kwi, (MsgType.SUBMISSION, MsgType.REVIEW))),
        ])
        result, usage = await self.rt.llm(ctx, env.to, "worker_execute", prompt, WorkerResult, work_item=kwi,
                                          worktree=worktree, check=check if conflicts else None)
        commit = await self.rt.git.commit_all(worktree, f"{kwi}: {result.summary}"[:200], f"adw {env.to}",
                                              protected=RUNTIME_OWNED_PATHS)
        head = commit or await self.rt.git.rev(branch)
        await self.rt.send(env.run, MsgType.SUBMISSION, env.to, task.sender, work_item=kwi, reply_to=env.id,
                           branch=branch, usage=usage, summary=result.summary[:1500],
                           payload={**result.model_dump(), "commit": head})

    async def submit_partial(self, env: Envelope, reason: str) -> None:
        """Hand a task the Worker could not finish within its attempts to the Leader as it stands (called by the
        runtime after the last attempt ran out of turns). Whatever the worktree holds is committed and submitted
        with ``outcome: "incomplete"``: the Leader decides (FEEDBACK continues from this state, REJECT restarts)
        instead of waiting for a submission that never comes. A conflict resolution that still has markers is
        not submitted (the caller then records the message as undeliverable)."""
        ctx = await self.ctx(env)
        view = await self.view(env)
        kwi = env.work_item or ""
        task = view.last(MsgType.TASK, work_item=kwi) or env
        worker_id = env.to.split("/")[-1]
        branch = env.branch or task.branch or naming.worker_branch(ctx.run, kwi, worker_id)
        worktree = await self.rt.git.ensure_worktree(branch)
        if task.payload.get("kind") in ("conflict", "sync"):
            left = GitService.files_with_markers(worktree, task.payload.get("conflicts", []))
            if left:
                raise RuntimeError(f"conflict markers remain in {left}: unfinished conflict work is not submitted")
        commit = await self.rt.git.commit_all(worktree, f"{kwi}: unfinished work"[:200], f"adw {env.to}",
                                              protected=RUNTIME_OWNED_PATHS)
        head = commit or await self.rt.git.rev(branch)
        summary = ("INCOMPLETE: the worker used every step of each attempt without submitting. The branch holds "
                   "the work done so far; it was not finished or verified by the worker.")
        await self.rt.send(env.run, MsgType.SUBMISSION, env.to, task.sender, work_item=kwi, reply_to=env.id,
                           branch=branch, summary=summary,
                           payload={"summary": summary, "files_changed": [], "tests_run": [], "notes": reason[:1000],
                                    "outcome": "incomplete", "commit": head})

"""Team roles: Leader and Worker."""

from __future__ import annotations

import logging
from pathlib import Path

from adw.agents.prompting import render
from adw.agents.schemas import ReviewDecision, RevisedWorkerProposal, TeamPlan, WorkerResult
from adw.domain.address import LOG, manager_address, team_unit, unit_path, worker_address
from adw.domain.envelope import SUMMARY_CHARS, Envelope, MsgType, Usage, Verdict
from adw.domain.org import slugify
from adw.domain.work import (
    CONFLICT_TASK,
    PROPOSAL_SCOPE,
    SYNC_TASK,
    WORK_SCOPE,
    WORK_TASK,
    RunView,
    child_item,
    leaf_id,
    parent_item,
    scope_of,
    task_kind,
)
from adw.gitops import naming
from adw.gitops.service import GitService
from adw.orchestration.base import (
    RESULT_SUMMARY_CHARS,
    AgentHandler,
    conflict_review_payload,
    history_of,
)
from adw.orchestration.context import RunContext
from adw.orchestration.dag import join_contracts, validate_dag
from adw.orchestration.ownership import normalize_path, ownership_problem, owns, task_paths, usable_paths
from adw.project import RUNTIME_OWNED_PATHS
from adw.tools.fs import EDIT_FILE, REVERT_FILE, WRITE_FILE

log = logging.getLogger(__name__)

_FILE_WRITE_TOOLS = frozenset({WRITE_FILE, EDIT_FILE})  # the tools a Worker puts a file into its worktree with


_COMMANDS = "commands_recorded"  # in a Worker's SUBMISSION: its commands of the round as the tool layer saw them
MAX_COMMANDS = 60
_RESOLUTION_TASKS = (CONFLICT_TASK, SYNC_TASK)  # tasks that resolve a merge: their paths do not bind them
_INCOMPLETE = "incomplete"  # ``outcome`` in the SUBMISSION of work the Worker could not finish
_MERGED = "merged"  # results of ``LeaderAgent._merge_worker``
_CONFLICT = "conflict"
_REJECTED = "rejected"
_TASK_PREFIX = "K"  # the id of a task of a team plan is this and a number
_SYNC_PREFIX = "S"  # the id of a task that synchronizes the team with the upper branch
_NAMED_FILES = 20  # files a message to a Worker, a note or a log line lists by name
_PERSONA_CHARS = 300  # characters of a worker's persona the Leader sees when it plans
_COMMIT_SUBJECT_CHARS = 200  # characters of the subject of a Worker's commit
_BYPRODUCTS_REPORTED = 50  # removed by-products a SUBMISSION names
_REASON_CHARS = 1000  # characters kept of the reason an unfinished task is handed over with


def recorded_commands(ran: list[dict[str, str]]) -> list[str]:
    """The record for the reviewer: one line a command, the last ``MAX_COMMANDS`` of a long turn."""
    lines = [f"{c['command']} -> {c['outcome']}" for c in ran]
    return lines if len(lines) <= MAX_COMMANDS else [f"({len(lines) - MAX_COMMANDS} earlier commands left out)", *lines[-MAX_COMMANDS:]]


def _scope_error(paths: list[str], outside: list[str]) -> str:
    """What a Worker is told when its worktree holds changes outside the paths of its task. The files to undo
    come first and by name: a Worker that read the earlier wording ("outside the paths of this task [its path]:
    [the files]") undid its own deliverable, six attempts in a row."""
    listed = ", ".join(f"`{f}`" for f in outside[:_NAMED_FILES]) + (
        f" and {len(outside) - _NAMED_FILES} more" if len(outside) > _NAMED_FILES else "")
    return (f"not accepted: these files were changed outside the paths of your task and are not yours to change: "
            f"{listed}. Call `{REVERT_FILE}` on each of them, with the path exactly as written here, then call "
            f"`submit` again. Do not revert the files inside your paths ({', '.join(paths)}). If the task cannot "
            "be completed without a change outside your paths, revert it anyway, finish what your paths allow, "
            "and name the needed change in `notes` so the Leader assigns it.")


PLANNING_RULES = (
    "Give every task the `paths` it creates or changes (files, or directories that cover everything under "
    "them). Two tasks must not share a path unless one lists the other in `depends_on`: it is then issued when "
    "the other is merged and starts from that result, instead of both editing the file in parallel and failing "
    "to merge. Put a shared file (a changelog, a package __init__, a build file) into exactly one task, or order "
    "the tasks that need it. State in `contracts` what the tasks share: file and module names, the names and "
    "signatures of classes and functions, data formats. Every worker gets the contracts verbatim and builds "
    "against them without seeing the other tasks."
)


def _author(address: str) -> str:
    """The author name of a commit made for the agent at ``address``."""
    return f"adw {address}"


def team_path(address: str) -> tuple[str, str]:
    dept, team = unit_path(address)[:2]
    return dept, team


class LeaderAgent(AgentHandler):
    async def handle(self, env: Envelope) -> None:
        scope = scope_of(env)
        match env.type:
            case MsgType.WORK_ORDER:
                await self.decompose(env, note=env.payload.get("note"))
            case MsgType.SUBMISSION:
                await self.on_worker_submission(env)
            case MsgType.REVIEW if scope == PROPOSAL_SCOPE:
                await self.on_proposal_review(env)
            case MsgType.REVIEW if env.verdict == Verdict.FEEDBACK:
                await self.on_superior_feedback(env)
            case _:
                return  # APPROVE needs no action; REJECT is followed by a new WORK_ORDER

    # ------------------------------------------------------------------ planning
    async def decompose(self, env: Envelope, note: str | None = None, feedback: dict | None = None,
                        allow_new_workers: bool = True) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        dept_id, team_id = team_path(env.to)
        team = ctx.org.department(dept_id).team(team_id)
        twi = env.work_item or ""
        order = view.last(MsgType.WORK_ORDER, work_item=twi)
        order_payload = order.payload if order else env.payload
        workers = {w.id: w.persona[:_PERSONA_CHARS] or w.name for w in team.workers}
        enforce = self.rt.cfg.workflow.enforces_ownership

        async def check(plan: TeamPlan) -> str | None:
            if not plan.tasks:
                return "create at least one task"
            count = len(plan.tasks)
            for i, t in enumerate(plan.tasks, 1):
                try:
                    if slugify(t.worker) != t.worker:
                        return f"worker id {t.worker!r} must be a lowercase slug like {slugify(t.worker)!r}"
                except ValueError as exc:
                    return str(exc)
                if t.worker not in workers and t.new_worker is None:
                    return f"worker {t.worker!r} does not exist; provide new_worker or use one of {list(workers)}"
                if t.worker not in workers and not allow_new_workers and workers:
                    return (f"a new worker was just declined for this work order; assign the tasks to the "
                            f"existing workers {list(workers)}")
                bad = [d for d in t.depends_on if not 1 <= d <= count or d == i]
                if bad:
                    return f"task {i}: depends_on {bad} must be positions of other tasks of this plan (1..{count})"
            parts = {str(i): (t.paths, [str(d) for d in t.depends_on]) for i, t in enumerate(plan.tasks, 1)}
            problem = validate_dag({k: deps for k, (_, deps) in parts.items()})
            if not problem and enforce:
                problem = ownership_problem(parts, "task")
                if not problem and count > 1 and not plan.contracts.strip():
                    problem = ("with several tasks, `contracts` must state what they share (file and module "
                               "names, names and signatures, data formats)")
            return problem

        branch = naming.team_branch(ctx.run, twi)
        prompt = render(f"Split the team work order {twi} into worker tasks.", [
            ("Team work order", order_payload),
            ("Team", {"id": team.id, "specialty": team.specialty}),
            ("Existing workers", workers or "none yet"),
            ("Feedback to address (create tasks that fix it)", feedback),
            ("Note", note),
            ("Tasks already done", history_of(view, twi, (MsgType.SUBMISSION,))),
            ("Planning rules", PLANNING_RULES if enforce else None),
            ("How to inspect the code", f"read_file_at / list_files_at / grep_at on ref '{branch}'"),
        ])
        plan, usage = await self.rt.llm(ctx, env.to, "leader_decompose", prompt, TeamPlan, work_item=twi, check=check)
        # Ids continue after every task ever planned for this work order, issued or not: a task that still
        # waits for the one it depends on has no TASK message yet, and its id must not be given out again.
        start = max(self._task_numbers(view, twi), default=0) + 1
        ids = [f"{_TASK_PREFIX}{start + i}" for i in range(len(plan.tasks))]
        tasks = [{"id": ids[i], "worker": t.worker, "instructions": t.instructions,
                  "paths": [normalize_path(p) for p in t.paths], "depends_on": [ids[d - 1] for d in t.depends_on],
                  "new_worker": t.new_worker.model_dump(mode="json") if t.new_worker else None}
                 for i, t in enumerate(plan.tasks)]
        await self.rt.send(env.run, MsgType.TEAM_PLAN, env.to, LOG, work_item=twi, reply_to=env.id, usage=usage,
                           summary=f"{len(tasks)} tasks", payload={"tasks": tasks, "contracts": plan.contracts})
        proposed: set[str] = set()
        for t in tasks:
            if t["worker"] not in workers and t["worker"] not in proposed:
                proposed.add(t["worker"])
                created = f"Create worker {t['worker']}: {t['new_worker']['rationale']}"
                await self.rt.send(env.run, MsgType.WORKER_PROPOSAL, env.to, manager_address(dept_id),
                                   work_item=twi, summary=created[:SUMMARY_CHARS],
                                   payload={"worker": t["worker"], "spec": t["new_worker"],
                                            "team_path": team_unit(dept_id, team_id)})
        if not proposed:
            await self.dispatch_tasks(ctx, env.to, twi)

    @staticmethod
    def _task_numbers(view: RunView, twi: str) -> list[int]:
        ids = {leaf_id(c) for c in view.children(twi)}
        ids |= {str(t.get("id", "")) for p in view.of_type(MsgType.TEAM_PLAN) if p.work_item == twi
                for t in p.payload.get("tasks", [])}
        return [int(i[1:]) for i in ids if i.startswith(_TASK_PREFIX) and i[1:].isdigit()]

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
            revision = f"Revised worker {proposal.payload['worker']}: {revised.spec.rationale}"
            await self.rt.send(env.run, MsgType.WORKER_PROPOSAL, env.to, manager_address(dept_id),
                               work_item=twi, reply_to=env.id, usage=usage, summary=revision[:SUMMARY_CHARS],
                               payload={"worker": proposal.payload["worker"], "spec": revised.spec.model_dump(mode="json"),
                                        "team_path": team_unit(dept_id, team_id)})
        else:
            order = view.last(MsgType.WORK_ORDER, work_item=twi)
            await self.decompose(order or env, note=f"Worker {env.payload.get('worker')} was rejected: "
                                                    f"{env.payload.get('comments', '')}. Use existing workers.",
                                 allow_new_workers=False)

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
        order = view.last(MsgType.WORK_ORDER, work_item=twi)
        contracts = join_contracts(order.payload.get("contracts") if order else None, plan.payload.get("contracts"))
        for t in tasks:
            kwi = child_item(twi, t['id'])
            if view.is_issued(kwi):
                continue
            if any(not view.is_approved(child_item(twi, dep)) for dep in t.get("depends_on", [])):
                continue  # issued when what it depends on is merged: its branch then starts from that result
            branch = naming.worker_branch(ctx.run, kwi, t["worker"])
            await self.rt.git.create_branch(branch, team_branch)
            await self.rt.git.ensure_worktree(branch)
            await self.rt.send(ctx.run, MsgType.TASK, me, worker_address(dept_id, team_id, t["worker"]),
                               work_item=kwi, branch=branch, summary=t["instructions"][:SUMMARY_CHARS],
                               payload={"instructions": t["instructions"], "kind": WORK_TASK,
                                        "paths": t.get("paths", []), "contracts": contracts})

    # ------------------------------------------------------------------ worker results
    async def on_worker_submission(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        kwi = env.work_item or ""
        twi = parent_item(kwi)
        team_branch = naming.team_branch(ctx.run, twi)
        worker_branch = env.branch or ""
        task = view.last(MsgType.TASK, work_item=kwi)
        if task is not None and task_kind(task) == CONFLICT_TASK:
            # The work was approved before; this is its conflict resolution. It is merged at once: a second
            # review turn takes minutes, in which the next task lands on the team branch and the conflict is
            # back (the second test run resolved one task's conflicts twice over for that reason).
            if await self._merge_worker(ctx, env, view, kwi, team_branch, worker_branch) == _MERGED:
                comments = "Conflict resolved; merged into the team branch."
                await self.rt.send(env.run, MsgType.REVIEW, env.to, env.sender, work_item=kwi, reply_to=env.id,
                                   summary=comments, payload={"verdict": Verdict.APPROVE.value, "comments": comments})
                await self.dispatch_tasks(ctx, env.to, twi)
                await self.maybe_submit(ctx, env.to, twi)
            return
        prompt = render(f"Worker result for task {kwi}. Review it.", [
            ("Task", task.payload if task else None),
            ("Submission (the worker's own account)", {k: v for k, v in env.payload.items() if k != _COMMANDS}),
            ("Commands the worker ran in this round, as the runtime recorded them (anything it quotes from a "
             "command that is not here was not produced by running it)",
             (env.payload[_COMMANDS] or "none: the worker ran no command in this round") if _COMMANDS in env.payload else None),
            ("Paths the worker may change (the runtime refuses a submission that changes anything else; to let it "
             "change another file, list the file in `add_paths`)", task_paths(view, kwi) or None),
            ("Unfinished work", "The worker ran out of steps and did not finish or verify this. Judge the branch "
                                "as it is: APPROVE only if the diff already satisfies the task; otherwise FEEDBACK "
                                "with the exact remaining steps (the worker continues from this branch), split "
                                "small, or REJECT to restart." if env.payload.get("outcome") == _INCOMPLETE else None),
            ("How to inspect", f"view_diff(base='{team_branch}', head='{worker_branch}')"),
            ("History", history_of(view, kwi)),
        ])
        decision, usage = await self.rt.llm(ctx, env.to, "leader_review", prompt, ReviewDecision, work_item=kwi)
        ruling = await self.enforce_limits(
            env, view, kwi, env.to, decision.verdict, decision.comments, usage=usage,
            superior=manager_address(team_path(env.to)[0]), required_changes=decision.required_changes,
            inspect=f"view_diff(base='{team_branch}', head='{worker_branch}')")
        verdict, comments = ruling.verdict, ruling.comments
        if verdict == Verdict.APPROVE:
            if await self._merge_worker(ctx, env, view, kwi, team_branch, worker_branch,
                                        usage=ruling.usage) != _MERGED:
                return
        # Paths that the Leader or, at the round limit, its superior added to the task with this verdict. Only
        # a task that has paths can get more: one without them is not restricted, and must not become so.
        scoped = task_paths(view, kwi)
        added = [p for p in usable_paths([*decision.add_paths, *ruling.add_paths]) if p not in scoped] \
            if scoped and verdict != Verdict.APPROVE else []
        await self.rt.send(env.run, MsgType.REVIEW, env.to, env.sender, work_item=kwi, reply_to=env.id,
                           usage=ruling.usage, summary=comments[:SUMMARY_CHARS],
                           payload={"verdict": verdict.value, "comments": comments,
                                    "required_changes": decision.required_changes,
                                    **({"add_paths": added} if added else {}), **ruling.extra})
        if verdict == Verdict.REJECT:
            await self._restart_task(env, view, kwi, team_branch, worker_branch, comments, [*scoped, *added])
        elif verdict == Verdict.APPROVE:
            await self.dispatch_tasks(ctx, env.to, twi)  # the tasks that waited for this one
            await self.maybe_submit(ctx, env.to, twi)

    async def _restart_task(self, env: Envelope, view: RunView, kwi: str, team_branch: str, worker_branch: str,
                            reason: str, paths: list[str] | None = None) -> None:
        """The worker branch goes back to the team branch and the task is issued again with the reason noted.
        ``paths`` are what the Worker may change in the new attempt: those of the task and what its reviewers
        added (the reviews that added them belong to the attempt that ends here)."""
        work = next((e for e in reversed(view.for_item(kwi))
                     if e.type == MsgType.TASK and task_kind(e) == WORK_TASK), None)
        await self.rt.git.reset_branch(worker_branch, team_branch)
        await self.rt.send(env.run, MsgType.TASK, env.to, env.sender, work_item=kwi, branch=worker_branch,
                           summary=f"Redo from scratch: {reason}"[:SUMMARY_CHARS],
                           payload={**(work.payload if work else {}), "kind": WORK_TASK,
                                    **({"paths": paths} if paths else {}),
                                    "note": f"Your previous attempt was rejected: {reason}"})

    async def _merge_worker(self, ctx: RunContext, env: Envelope, view: RunView, kwi: str, team_branch: str,
                            worker_branch: str, *, usage: Usage | None = None, retried: bool = False) -> str:
        """Merge an approved worker branch into the team branch. Returns ``"merged"``; ``"conflict"`` when the
        worker got a task to resolve the conflicts (the team branch is merged into its tree); or ``"rejected"``
        when the conflict came back ``workflow.max_feedback_rounds`` times and the task restarts on the current
        team branch instead. ``usage`` is the spend of the review turn that approved the work: when no REVIEW
        follows (a conflict), it rides on the message sent here, or the budget never sees it."""
        result = await self.rt.git.merge(team_branch, worker_branch, f"Merge {kwi} into team")
        if result.merged:
            await self.rt.send(env.run, MsgType.MERGE_NOTICE, env.to, LOG, work_item=kwi, branch=team_branch,
                               payload={"source": worker_branch, "target": team_branch, "commit": result.commit})
            await self.rt.release_worktree(worker_branch)  # the work is in the team branch: its build tree can go
            return _MERGED
        worktree = await self.rt.git.ensure_worktree(worker_branch)
        conflicts = await self.rt.git.merge_into_worktree(worktree, team_branch, _author(env.sender))
        if not conflicts:  # git resolved it inside the worktree; retry once
            if retried:
                raise RuntimeError(f"merging {worker_branch} into {team_branch} keeps failing without conflicts")
            return await self._merge_worker(ctx, env, view, kwi, team_branch, worker_branch, usage=usage, retried=True)
        rounds = sum(1 for e in view.for_item(kwi) if e.type == MsgType.TASK and task_kind(e) == CONFLICT_TASK)
        if rounds >= self.rt.cfg.workflow.max_feedback_rounds:
            note = (f"The result conflicted with the team branch through {rounds} resolution rounds (files: "
                    f"{conflicts}); the task restarts on the current team branch")
            await self.rt.send(env.run, MsgType.ESCALATION, env.to, LOG, work_item=kwi, reply_to=env.id,
                               summary=note, payload={"open_issues": note, "scope": WORK_SCOPE,
                                                      "conflict_rounds": rounds})
            # the conflict marker keeps this REJECT out of the quality rounds (RunView.attempt_rounds)
            await self.rt.send(env.run, MsgType.REVIEW, env.to, env.sender, work_item=kwi, reply_to=env.id,
                               usage=usage, summary=note[:SUMMARY_CHARS],
                               payload=conflict_review_payload(team_branch, conflicts, note, Verdict.REJECT))
            await self._restart_task(env, view, kwi, team_branch, worker_branch, note)
            return _REJECTED
        await self.rt.send(env.run, MsgType.TASK, env.to, env.sender, work_item=kwi, branch=worker_branch,
                           usage=usage,
                           summary=f"Approved, but it conflicts with the team branch in {conflicts}. Resolve them.",
                           payload={"kind": CONFLICT_TASK, "conflicts": conflicts,
                                    "instructions": "Resolve the merge conflicts in the listed files, keeping the "
                                                    "intent of both sides. Remove all conflict markers."})
        return _CONFLICT

    async def maybe_submit(self, ctx: RunContext, me: str, twi: str) -> None:
        view = await self.rt.view(ctx.run)
        tasks = view.children(twi)
        if not tasks or not all(view.is_approved(t) for t in tasks) or not view.open_for_submission(twi):
            return
        plan = view.last(MsgType.TEAM_PLAN, work_item=twi)
        if plan is not None and any(not view.is_issued(child_item(twi, t['id'])) for t in plan.payload.get("tasks", [])):
            return  # a task of the plan still waits for the one it depends on
        order = view.last(MsgType.WORK_ORDER, work_item=twi)
        summaries = [f"{t}: {e.payload.get('summary', '')}" for t in tasks
                     for e in [view.last(MsgType.SUBMISSION, work_item=t)] if e is not None]
        await self.rt.send(ctx.run, MsgType.SUBMISSION, me,
                           order.sender if order else manager_address(team_path(me)[0]),
                           work_item=twi, branch=naming.team_branch(ctx.run, twi),
                           summary=f"Team result for {twi}",
                           payload={"summary": "\n".join(summaries)[:RESULT_SUMMARY_CHARS]})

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
        synced = sum(1 for c in view.children(twi) if leaf_id(c).startswith(_SYNC_PREFIX))
        sid = f"{_SYNC_PREFIX}{synced + 1}"
        kwi = child_item(twi, sid)
        branch = naming.worker_branch(ctx.run, kwi, worker)
        await self.rt.git.create_branch(branch, naming.team_branch(ctx.run, twi))
        worktree = await self.rt.git.ensure_worktree(branch)
        assignee = worker_address(dept_id, team_id, worker)
        conflicts = await self.rt.git.merge_into_worktree(worktree, conflict["sync_ref"], _author(assignee))
        synchronize = f"Synchronize with {conflict['sync_ref']}; conflicts: {conflicts or 'none'}"
        await self.rt.send(env.run, MsgType.TASK, env.to, assignee, work_item=kwi,
                           branch=branch, reply_to=env.id, summary=synchronize[:SUMMARY_CHARS],
                           payload={"kind": SYNC_TASK, "conflicts": conflicts,
                                    "instructions": "The upper branch was merged into your branch. Resolve every "
                                                    "conflict marker in the listed files (if any), keeping both "
                                                    "sides' intent, then submit."})


class WorkerAgent(AgentHandler):
    async def handle(self, env: Envelope) -> None:
        if env.type == MsgType.TASK or (
            env.type == MsgType.REVIEW and env.verdict == Verdict.FEEDBACK and scope_of(env) == WORK_SCOPE
        ):
            await self.execute(env)

    async def execute(self, env: Envelope) -> None:
        ctx = await self.ctx(env)
        view = await self.view(env)
        kwi = env.work_item or ""
        task = view.last(MsgType.TASK, work_item=kwi) or env
        worker_id = unit_path(env.to)[-1]
        branch = env.branch or task.branch or naming.worker_branch(ctx.run, kwi, worker_id)
        worktree = await self.rt.git.ensure_worktree(branch)
        conflicts = task.payload.get("conflicts", []) if task_kind(task) in _RESOLUTION_TASKS else []
        # The paths of the task are binding for work tasks only: resolving a conflict touches the files the
        # other side changed.
        paths = task_paths(view, kwi)  # with what a reviewer or an arbiter added since the task was issued
        scoped = bool(paths) and self.rt.cfg.workflow.enforces_ownership

        byproducts: list[str] = []

        async def check(_: WorkerResult) -> str | None:
            left = GitService.files_with_markers(worktree, conflicts) if conflicts else []
            if left:
                return f"conflict markers remain in {left}"
            if scoped:
                removed, outside = await self.outside_scope(env.to, worktree, paths)
                byproducts.extend(f for f in removed if f not in byproducts)
                if outside:
                    return _scope_error(paths, outside)
            return None

        prompt = render(f"Task {kwi}.", [
            ("Instructions", task.payload.get("instructions", task.summary)),
            ("Paths you own (create and change files only here)", paths if scoped else None),
            ("Contracts shared with the other tasks (build against them exactly)", task.payload.get("contracts")),
            ("Note", task.payload.get("note")),
            ("Files with merge conflicts", conflicts),
            ("Review feedback to address", env.payload if env.type == MsgType.REVIEW else None),
            ("Previous rounds", history_of(view, kwi, (MsgType.SUBMISSION, MsgType.REVIEW))),
        ])
        ran: list[dict[str, str]] = []
        result, usage = await self.rt.llm(ctx, env.to, "worker_execute", prompt, WorkerResult, work_item=kwi,
                                          worktree=worktree, check=check if conflicts or scoped else None, commands=ran)
        commit = await self.rt.git.commit_all(worktree, f"{kwi}: {result.summary}"[:_COMMIT_SUBJECT_CHARS],
                                              _author(env.to), protected=RUNTIME_OWNED_PATHS)
        head = commit or await self.rt.git.rev(branch)
        await self.rt.send(env.run, MsgType.SUBMISSION, env.to, task.sender, work_item=kwi, reply_to=env.id,
                           branch=branch, usage=usage, summary=result.summary[:SUMMARY_CHARS],
                           payload={**result.model_dump(), "commit": head, _COMMANDS: recorded_commands(ran),
                                    **({"byproducts_removed": byproducts[:_BYPRODUCTS_REPORTED]}
                                       if byproducts else {})})

    async def outside_scope(self, agent: str, worktree: Path, paths: list[str]) -> tuple[list[str], list[str]]:
        """``(removed, outside)``: what the worktree holds outside the task's ``paths``, after removing what the
        Worker did not put there itself.

        A new file that none of the Worker's file tools wrote is a by-product of a command it ran: a build tool
        left it next to the sources and the project does not ignore it. It is not the Worker's change, so it is
        deleted: not held against the Worker, and not committed (two Workers committing the same by-product
        would conflict). In the third test run CMake asked the Zig compiler to write to ``-``, Zig wrote a file
        of that name into the worktree, and a Worker that never touched it had every submission refused, six
        attempts long, until the run stopped. ``outside`` is what remains: files the Worker wrote or changed."""
        changed = [f for f in await self.rt.git.changed_files(worktree)
                   if not owns(paths, f) and f not in RUNTIME_OWNED_PATHS]
        if not changed:
            return [], []
        written = {normalize_path(target) for who, tool, target in self.rt.audit.entries
                   if who == agent and tool in _FILE_WRITE_TOOLS}
        untracked = set(await self.rt.git.untracked_files(worktree))
        removed = [f for f in changed if f in untracked and f not in written]
        for name in removed:
            (worktree / name).unlink(missing_ok=True)
        if removed:
            log.info("%s: removed by-products of its commands outside the task's paths: %s", agent,
                     removed[:_NAMED_FILES])
        return removed, [f for f in changed if f not in removed]

    async def submit_partial(self, env: Envelope, reason: str) -> None:
        """Hand a task the Worker could not finish within its attempts to the Leader as it stands (called by the
        runtime after the last attempt failed). What the worktree holds inside the task's paths is committed and submitted
        with ``outcome: "incomplete"``: the Leader decides (FEEDBACK continues from this state, REJECT restarts)
        instead of waiting for a submission that never comes. A conflict resolution that still has markers is
        not submitted (the caller then records the message as undeliverable)."""
        ctx = await self.ctx(env)
        view = await self.view(env)
        kwi = env.work_item or ""
        task = view.last(MsgType.TASK, work_item=kwi) or env
        worker_id = unit_path(env.to)[-1]
        branch = env.branch or task.branch or naming.worker_branch(ctx.run, kwi, worker_id)
        worktree = await self.rt.git.ensure_worktree(branch)
        if task_kind(task) in _RESOLUTION_TASKS:
            left = GitService.files_with_markers(worktree, task.payload.get("conflicts", []))
            if left:
                raise RuntimeError(f"conflict markers remain in {left}: unfinished conflict work is not submitted")
        # The paths of the task bind unfinished work as well: what lies outside them is not committed.
        paths = task.payload.get("paths") or [] if task_kind(task) == WORK_TASK else []
        removed: list[str] = []
        undone: list[str] = []
        if paths and self.rt.cfg.workflow.enforces_ownership:
            removed, undone = await self.outside_scope(env.to, worktree, paths)
            await self.rt.git.discard(worktree, undone)
        commit = await self.rt.git.commit_all(worktree, f"{kwi}: unfinished work"[:_COMMIT_SUBJECT_CHARS],
                                              _author(env.to), protected=RUNTIME_OWNED_PATHS)
        head = commit or await self.rt.git.rev(branch)
        summary = ("INCOMPLETE: the worker did not deliver an accepted result in any of its attempts. The branch "
                   "holds the work done so far; it was not finished or verified by the worker.")
        notes = reason[:_REASON_CHARS] + (
            f"\nThe runtime undid changes outside the paths of the task: {undone[:_NAMED_FILES]}."
            if undone else "")
        await self.rt.send(env.run, MsgType.SUBMISSION, env.to, task.sender, work_item=kwi, reply_to=env.id,
                           branch=branch, summary=summary,
                           payload={"summary": summary, "files_changed": [], "tests_run": [], "notes": notes,
                                    "outcome": _INCOMPLETE, "commit": head,
                                    **({"byproducts_removed": removed[:_BYPRODUCTS_REPORTED]}
                                       if removed else {})})

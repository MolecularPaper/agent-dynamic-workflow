"""Reviews at their round limit, and who may change which files.

The second test run accepted 277 submissions on its own when a reviewer's rounds were spent (among them reviews
saying "Do not merge"), and re-issued 18-27% of its tasks to resolve merge conflicts between workers that had
edited the same files in parallel. A review at its limit is now ruled on by the reviewer's superior, and the
parts of a plan declare their paths: parts that share one are ordered, and a worker cannot submit outside its own.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from src.domain.envelope import Envelope, MsgType, StoredMessage, Verdict
from src.domain.org import REGISTRY_PATH
from src.domain.work import RunView
from src.gitops import naming
from src.orchestration.dag import join_contracts
from src.orchestration.director import planned_checks
from src.orchestration.ownership import (
    normalize_path,
    ownership_problem,
    owns,
    paths_overlap,
    shared_paths,
    task_paths,
    usable_paths,
)
from src.tools.base import ToolBox
from src.tools.fs import fs_tools
from tests.conftest import build_runtime, sh

LDR, WKR, MGR = "ldr:develop/core", "wkr:develop/core/alice", "mgr:develop"
WI, TWI, KWI = "W1/develop", "W1/develop/core", "W1/develop/core/K1"


class Script:
    """The scripted model: one answer per turn name (a submit payload, or a callable for multi-step turns)."""

    def __init__(self, **turns) -> None:
        self.turns = turns
        self.log: list[tuple[str, str]] = []
        self.prompts: dict[str, str] = {}

    def __call__(self, request, step):
        turn = request.metadata["turn"]
        if step == 0:
            self.log.append((turn, request.metadata["agent"]))
            self.prompts[turn] = request.messages[0].content
        answer = self.turns[turn]
        return answer(request, step) if callable(answer) else [("submit", answer)]

    def count(self, turn: str) -> int:
        return sum(1 for t, _ in self.log if t == turn)


async def team_run(repo, script, **kw):
    """A run whose develop department has the team ``core`` (worker ``alice``) and its branches, with the task
    K1 issued to alice."""
    rt, messenger, provider, pr = build_runtime(repo, script, **kw)
    run = await rt.start_run("main", "x")
    ctx = await rt.context(run)

    def staff(org):
        org.add_team("develop", "core", "Core", "python")
        org.add_worker("develop", "core", "alice", "Alice", "careful")
        org.add_team("develop", "ui", "UI", "interface")
        org.add_worker("develop", "ui", "ula", "Ula", "careful")

    await rt.apply_org(ctx, staff, "staffed")
    dept_branch, team_branch = naming.dept_branch(run, WI), naming.team_branch(run, TWI)
    worker_branch = naming.worker_branch(run, KWI, "alice")
    await rt.git.create_branch(dept_branch, ctx.work_branch)
    await rt.git.create_branch(team_branch, dept_branch)
    await rt.git.create_branch(worker_branch, team_branch)
    await rt.send(run, MsgType.WORK_ORDER, MGR, LDR, work_item=TWI, branch=team_branch, payload={"objective": "core"})
    await rt.send(run, MsgType.TASK, LDR, WKR, work_item=KWI, branch=worker_branch,
                  payload={"instructions": "write a.py", "kind": "work"})
    return rt, messenger, run, ctx


def submission(run: str, branch: str | None = None, **payload) -> Envelope:
    return Envelope(run=run, type=MsgType.SUBMISSION, sender=WKR, to=LDR, work_item=KWI, branch=branch,
                    summary="done", payload={"summary": "done", **payload})


async def spend_rounds(rt, run: str, reviewer: str, to: str, work_item: str, verdict: str = "FEEDBACK", n: int = 3):
    for i in range(n):
        await rt.send(run, MsgType.REVIEW, reviewer, to, work_item=work_item,
                      payload={"verdict": verdict, "comments": f"round {i + 1}"})


async def view_of(messenger, run: str) -> RunView:
    return RunView(await messenger.history(run))


FEEDBACK = {"verdict": "FEEDBACK", "comments": "Do not merge: the naming is still off", "required_changes": ["rename"]}


# ---------------------------------------------------------------------------- the round limit
def _env(type_, sender, to, work_item=KWI, **payload) -> Envelope:
    return Envelope(run="r", type=type_, sender=sender, to=to, work_item=work_item, payload=payload)


def test_rounds_are_counted_per_attempt_and_rejects_over_the_whole_item():
    from src.domain.envelope import StoredMessage

    def view(*envs) -> RunView:
        return RunView(StoredMessage(envelope=e, message_id=str(i)) for i, e in enumerate(envs))

    fb = _env(MsgType.REVIEW, LDR, WKR, verdict="FEEDBACK")
    rj = _env(MsgType.REVIEW, LDR, WKR, verdict="REJECT")
    task = _env(MsgType.TASK, LDR, WKR, kind="work")
    assert view(task, fb, fb).attempt_rounds(KWI, LDR) == (2, 0, 0)
    # a REJECT and the re-issue start a new attempt: its first FEEDBACK is round one, not "over the limit"
    assert view(task, fb, fb, fb, rj, task, fb).attempt_rounds(KWI, LDR) == (1, 1, 0)
    # a superior's "revise" gives the attempt one more set of rounds, once
    revise = _env(MsgType.ARBITRATION, MGR, "log", decision="revise", reviewer=LDR)
    assert view(task, fb, fb, fb, revise, fb).attempt_rounds(KWI, LDR) == (1, 0, 1)
    accept = _env(MsgType.ARBITRATION, MGR, "log", decision="accept", reviewer=LDR)
    assert view(task, fb, accept).attempt_rounds(KWI, LDR) == (1, 0, 0)
    # merge-conflict notices and tasks are not quality rounds and start no new attempt
    conflict = _env(MsgType.REVIEW, LDR, WKR, verdict="FEEDBACK", conflict={"sync_ref": "x", "files": []})
    conflict_task = _env(MsgType.TASK, LDR, WKR, kind="conflict")
    assert view(task, fb, conflict, conflict_task, fb).attempt_rounds(KWI, LDR) == (2, 0, 0)
    assert view(task, fb, _env(MsgType.REVIEW, "other", WKR, verdict="FEEDBACK")).attempt_rounds(KWI, LDR) == (1, 0, 0)


async def test_at_the_limit_the_superior_rules_and_an_accept_is_marked_as_forced(repo):
    script = Script(leader_review=FEEDBACK,
                    arbitrate={"decision": "accept", "instructions": "the naming nit stays", "rationale": "meets the task"})
    rt, messenger, run, ctx = await team_run(repo, script)
    await spend_rounds(rt, run, LDR, WKR, KWI)
    env = submission(run, naming.worker_branch(run, KWI, "alice"))
    await rt.handlers["ldr"].on_worker_submission(env)
    view = await view_of(messenger, run)
    assert script.log == [("leader_review", LDR), ("arbitrate", MGR)]  # the Manager decided, in one turn
    assert "reached its round limit" in script.prompts["arbitrate"] and "Do not merge" in script.prompts["arbitrate"]
    assert "['accept', 'revise', 'redo']" in script.prompts["arbitrate"]
    escalation = view.of_type(MsgType.ESCALATION)[-1]
    ruling = view.of_type(MsgType.ARBITRATION)[-1]
    assert escalation.payload["arbitration"] and escalation.payload["verdict"] == "FEEDBACK" and escalation.usage.usd > 0
    assert ruling.sender == MGR and ruling.reply_to == escalation.id and ruling.payload["decision"] == "accept"
    assert ruling.payload["reviewer"] == LDR and ruling.usage.usd > 0
    review = view.last(MsgType.REVIEW, work_item=KWI)
    assert review.verdict == Verdict.APPROVE and review.payload["forced"] and review.payload["decided_by"] == MGR
    assert review.summary.startswith(f"Accepted by {MGR} at the review limit") and review.usage is None
    # every turn that ran is on the ledger exactly once: the review on the escalation, the ruling on its record
    assert view.total_usage().usd == escalation.usage.usd + ruling.usage.usd
    assert view.last(MsgType.MERGE_NOTICE, work_item=KWI) is not None


@pytest.mark.parametrize("verdict", ["FEEDBACK", "REJECT"])
async def test_with_a_limit_of_zero_the_verdict_of_the_reviewer_stands_after_any_number_of_rounds(repo, verdict):
    script = Script(leader_review={**FEEDBACK, "verdict": verdict})
    rt, messenger, run, ctx = await team_run(repo, script)
    rt.cfg.workflow.max_feedback_rounds = rt.cfg.workflow.max_rejects = 0
    await spend_rounds(rt, run, LDR, WKR, KWI, verdict, n=10)
    await rt.handlers["ldr"].on_worker_submission(submission(run, naming.worker_branch(run, KWI, "alice")))
    view = await view_of(messenger, run)
    assert script.log == [("leader_review", LDR)]  # no limit: the Manager is not asked to rule
    assert view.of_type(MsgType.ESCALATION) == [] and view.of_type(MsgType.ARBITRATION) == []
    review = view.last(MsgType.REVIEW, work_item=KWI)
    assert review.verdict == Verdict(verdict) and "forced" not in review.payload
    assert view.last(MsgType.MERGE_NOTICE, work_item=KWI) is None


async def test_a_revise_ruling_binds_both_sides_and_is_given_once_per_attempt(repo):
    script = Script(leader_review=FEEDBACK,
                    arbitrate={"decision": "revise", "instructions": "1. rename f to g\n2. add the test", "rationale": "close"})
    rt, messenger, run, ctx = await team_run(repo, script)
    await spend_rounds(rt, run, LDR, WKR, KWI)
    branch = naming.worker_branch(run, KWI, "alice")
    await rt.handlers["ldr"].on_worker_submission(submission(run, branch))
    view = await view_of(messenger, run)
    review = view.last(MsgType.REVIEW, work_item=KWI)
    assert review.verdict == Verdict.FEEDBACK and "forced" not in review.payload
    assert review.summary.startswith(f"Binding instructions from {MGR}") and "rename f to g" in review.payload["comments"]
    assert view.attempt_rounds(KWI, LDR) == (1, 0, 1)  # the binding feedback is round one of the new set
    # the new set of rounds is spent as well: no second "revise"; the superior may only accept or restart
    await spend_rounds(rt, run, LDR, WKR, KWI, n=2)
    script.turns["arbitrate"] = lambda request, step: [("submit", {"decision": "revise", "instructions": "again"})] \
        if step == 0 else [("submit", {"decision": "redo", "instructions": "start from the interface"})]
    await rt.handlers["ldr"].on_worker_submission(submission(run, branch))
    view = await view_of(messenger, run)
    assert "['accept', 'redo']" in script.prompts["arbitrate"]
    review = view.last(MsgType.REVIEW, work_item=KWI)
    assert review.verdict == Verdict.REJECT and "decided to restart this work" in review.summary
    redo = view.last(MsgType.TASK, work_item=KWI)
    assert redo.payload["kind"] == "work" and "start from the interface" in redo.payload["note"]
    assert redo.payload["instructions"] == "write a.py"
    assert view.attempt_rounds(KWI, LDR) == (0, 1, 0)  # a fresh attempt


async def test_without_an_option_left_or_in_legacy_mode_nobody_is_consulted(repo):
    script = Script(leader_review={"verdict": "REJECT", "comments": "wrong again"})
    rt, messenger, run, ctx = await team_run(repo, script)
    await spend_rounds(rt, run, LDR, WKR, KWI, verdict="REJECT", n=2)  # the rejects are spent ...
    await rt.send(run, MsgType.ARBITRATION, MGR, "log", work_item=KWI, payload={"decision": "revise", "reviewer": LDR})
    await rt.handlers["ldr"].on_worker_submission(submission(run, naming.worker_branch(run, KWI, "alice")))
    view = await view_of(messenger, run)
    review = view.last(MsgType.REVIEW, work_item=KWI)
    assert script.count("arbitrate") == 0  # ... and so is the one revision: nothing to choose between
    assert review.verdict == Verdict.APPROVE and review.payload["forced"] and review.payload["decided_by"] == LDR
    assert "Accepted with open issues: wrong again" in review.summary

    legacy = Script(leader_review=FEEDBACK)
    rt, messenger, run, ctx = await team_run(repo.parent / "second" if False else repo, legacy)
    rt.cfg.workflow.review_limit_action = "accept"
    await spend_rounds(rt, run, LDR, WKR, KWI)
    await rt.handlers["ldr"].on_worker_submission(submission(run, naming.worker_branch(run, KWI, "alice")))
    review = (await view_of(messenger, run)).last(MsgType.REVIEW, work_item=KWI)
    assert legacy.count("arbitrate") == 0 and review.verdict == Verdict.APPROVE and review.payload["forced"]


async def test_a_new_worker_nobody_approved_is_not_created_at_the_limit(repo):
    script = Script(manager_review_worker={"verdict": "FEEDBACK", "comments": "an existing worker fits"})
    rt, messenger, run, ctx = await team_run(repo, script)
    spec = {"name": "Bob", "specialty": "python", "persona": "p", "rationale": "more hands"}
    proposal = None
    for i in range(4):
        proposal = await rt.send(run, MsgType.WORKER_PROPOSAL, LDR, MGR, work_item=TWI,
                                 payload={"worker": "bob", "spec": spec, "team_path": "develop/core"})
        if i < 3:
            await rt.send(run, MsgType.REVIEW, MGR, LDR, work_item=TWI, reply_to=proposal.id,
                          payload={"verdict": "FEEDBACK", "comments": "no", "scope": "proposal", "worker": "bob"})
    await rt.handlers["mgr"].on_worker_proposal(proposal)
    view = await view_of(messenger, run)
    review = view.last(MsgType.REVIEW, work_item=TWI)
    assert review.verdict == Verdict.REJECT and review.to == LDR and "Not approved" in review.summary
    assert [e.to for e in view.of_type(MsgType.WORKER_PROPOSAL)] == [MGR] * 4  # never forwarded to HR
    assert view.of_type(MsgType.ESCALATION)[-1].payload["declined"]
    # the Leader then plans with the workers it has: a plan that proposes another new worker is turned down
    script.turns["leader_decompose"] = lambda request, step: [("submit", {"tasks": [
        {"worker": "carl", "instructions": "x", "new_worker": spec}]})] if step == 0 else [
        ("submit", {"tasks": [{"worker": "alice", "instructions": "x"}]})]
    await rt.handlers["ldr"].on_proposal_review(review)
    plan = (await view_of(messenger, run)).last(MsgType.TEAM_PLAN, work_item=TWI)
    assert [t["worker"] for t in plan.payload["tasks"]] == ["alice"]


async def test_the_first_worker_of_a_team_is_created_at_the_limit_instead_of_proposed_again_forever(repo):
    """PR #14 review: a team without a worker can only answer a declined proposal with another proposal, so
    declining at the limit turned a path that ended (the forced approval) into a loop that only the budget
    stopped. A proposal the work cannot go on without is accepted at the limit, and its REJECTs are counted
    over every proposal of the work order: a new worker id does not start the count again."""
    spec = {"name": "Tom", "specialty": "build", "persona": "p", "rationale": "nobody is on the team yet"}
    twi = "W1/develop/tools"

    async def propose(rt, run, worker, to=MGR, sender="ldr:develop/tools", **extra):
        return await rt.send(run, MsgType.WORKER_PROPOSAL, sender, to, work_item=twi,
                             payload={"worker": worker, "spec": spec, "team_path": "develop/tools", **extra})

    # FEEDBACK round after round on one proposal
    script = Script(manager_review_worker={"verdict": "FEEDBACK", "comments": "say more about the persona"})
    rt, messenger, run, ctx = await team_run(repo, script)
    await rt.apply_org(ctx, lambda org: org.add_team("develop", "tools", "Tools", "build"), "an empty team")
    for _ in range(3):
        proposal = await propose(rt, run, "tom")
        await rt.handlers["mgr"].on_worker_proposal(proposal)
    view = await view_of(messenger, run)
    assert [e.verdict for e in view.of_type(MsgType.REVIEW) if e.work_item == twi] == [Verdict.FEEDBACK] * 3
    await rt.handlers["mgr"].on_worker_proposal(await propose(rt, run, "tom"))
    view = await view_of(messenger, run)
    forwarded = view.of_type(MsgType.WORKER_PROPOSAL)[-1]
    assert forwarded.to == "hr" and "Accepted with open issues" in forwarded.payload["manager_comments"]
    assert view.of_type(MsgType.ESCALATION)[-1].payload["forced"] and script.count("manager_review_worker") == 4

    # REJECT after REJECT, each answered with a proposal under another name
    script.turns["manager_review_worker"] = {"verdict": "REJECT", "comments": "no"}
    twi = "W2/develop/tools"
    for worker in ("ann", "ben"):
        await rt.handlers["mgr"].on_worker_proposal(await propose(rt, run, worker))
    view = await view_of(messenger, run)
    assert [e.verdict for e in view.of_type(MsgType.REVIEW) if e.work_item == twi] == [Verdict.REJECT] * 2
    await rt.handlers["mgr"].on_worker_proposal(await propose(rt, run, "cat"))
    view = await view_of(messenger, run)
    assert view.of_type(MsgType.WORKER_PROPOSAL)[-1].to == "hr"
    assert [e.verdict for e in view.of_type(MsgType.REVIEW) if e.work_item == twi] == [Verdict.REJECT] * 2

    # HR has the same bound: the third proposal creates the worker
    script.turns["hr_review_worker"] = {"verdict": "REJECT", "comments": "no"}
    for worker in ("ann", "ben"):
        await rt.handlers["hr"].on_worker_proposal(await propose(rt, run, worker, to="hr", sender=MGR))
    assert not ctx.org.department("develop").team("tools").workers
    await rt.handlers["hr"].on_worker_proposal(await propose(rt, run, "cat", to="hr", sender=MGR))
    assert [w.id for w in ctx.org.department("develop").team("tools").workers] == ["cat"]
    review = (await view_of(messenger, run)).last(MsgType.REVIEW, work_item=twi)
    assert review.verdict == Verdict.APPROVE and review.sender == "hr"

    # with a worker on the team the next proposal can be declined again: the work can go on without it
    await rt.handlers["hr"].on_worker_proposal(await propose(rt, run, "dan", to="hr", sender=MGR))
    review = (await view_of(messenger, run)).last(MsgType.REVIEW, work_item=twi)
    assert review.verdict == Verdict.REJECT and [w.id for w in ctx.org.department("develop").team("tools").workers] == ["cat"]


async def test_after_a_declined_team_the_plan_uses_the_teams_the_department_has(repo):
    """The same loop one level up: HR declines a new team, the Manager asks for a new plan, and the plan must
    not propose another new team under another name."""
    new_team = {"name": "Render", "specialty": "graphics", "rationale": "r"}

    def plan(request, step):
        if step == 0:
            return [("submit", {"summary": "s", "steps": ["x"], "assignments": [
                {"team": "render", "objective": "draw", "paths": ["gfx"], "new_team": new_team}]})]
        assert "a new team (gfx) was declined for this work order" in request.messages[-1].content
        return [("submit", {"summary": "s", "steps": ["x"], "assignments": [
            {"team": "ui", "objective": "draw", "paths": ["gfx"]}]})]

    script = Script(planner_plan=plan, hr_review_team={"verdict": "REJECT", "comments": "an existing team fits"})
    rt, messenger, run, ctx = await team_run(repo, script)
    await rt.send(run, MsgType.REVIEW, "hr", MGR, work_item=WI,
                  payload={"verdict": "REJECT", "comments": "no", "scope": "proposal", "team": "gfx"})
    request = await rt.send(run, MsgType.PLAN_REQUEST, MGR, "pln:develop", work_item=WI, payload={"note": "re-plan"})
    await rt.handlers["pln"].plan(request)
    sent = (await view_of(messenger, run)).last(MsgType.PLAN, work_item=WI)
    assert [a["team"] for a in sent.payload["assignments"]] == ["ui"]

    # a department without a team: its first team is created at the limit, whatever name the proposals carry
    await rt.apply_org(ctx, lambda org: org.department("develop").teams.clear(), "no teams left")
    assert not ctx.org.department("develop").teams
    for team in ("gfx", "render"):
        await rt.handlers["hr"].on_team_proposal(await rt.send(
            run, MsgType.TEAM_PROPOSAL, MGR, "hr", work_item="W2/develop", payload={"team": team, "spec": new_team}))
    assert not ctx.org.department("develop").teams
    await rt.handlers["hr"].on_team_proposal(await rt.send(
        run, MsgType.TEAM_PROPOSAL, MGR, "hr", work_item="W2/develop", payload={"team": "draw", "spec": new_team}))
    assert [t.id for t in ctx.org.department("develop").teams] == ["draw"]


async def test_an_organization_change_nobody_approved_is_not_applied_at_the_limit(repo):
    script = Script(director_review_org={"verdict": "FEEDBACK", "comments": "not justified"})
    rt, messenger, run, ctx = await team_run(repo, script)
    for _ in range(3):
        await rt.send(run, MsgType.REVIEW, "director", "hr", payload={"verdict": "FEEDBACK", "comments": "no", "scope": "org"})
    proposal = await rt.send(run, MsgType.ORG_PROPOSAL, "hr", "director", payload={
        "sufficient": False, "rationale": "r", "changes": [{
            "action": "create_department", "id": "security", "name": "Security", "specialty": "s",
            "division": "engineering", "rationale": "r"}]})
    await rt.handlers["director"].on_org_proposal(proposal)
    view = await view_of(messenger, run)
    review = view.of_type(MsgType.REVIEW)[-1]
    assert review.verdict == Verdict.APPROVE and review.payload["applied"] is False and review.payload["forced"]
    assert "was not applied" in review.payload["comments"] and not ctx.org.has_department("security")
    assert "security" not in await rt.git.read_file(ctx.work_branch, REGISTRY_PATH)


async def test_the_director_closes_an_order_at_its_limit_as_unresolved(repo):
    script = Script(director_review={"verdict": "FEEDBACK", "comments": "generator values are hardcoded"},
                    director_final={"title": "t", "summary": "Not fully met.", "details": "d", "risks": []})
    rt, messenger, run, ctx = await team_run(repo, script)
    head = ctx.org.division_head("engineering")
    await rt.send(run, MsgType.DISPATCH_PLAN, "director", "log", payload={"work_orders": [
        {"id": "W1", "division": "engineering", "objective": "build", "depends_on": [], "paths": ["src"]}]})
    await rt.send(run, MsgType.WORK_ORDER, "director", head, work_item="W1", payload={"objective": "build"})
    await spend_rounds(rt, run, "director", head, "W1")
    result = Envelope(run=run, type=MsgType.SUBMISSION, sender=head, to="director", work_item="W1", payload={"merges": []})
    await messenger.post(result)
    await rt.handlers["director"].on_submission(result)
    view = await view_of(messenger, run)
    review = view.last(MsgType.REVIEW, work_item="W1")
    assert script.count("arbitrate") == 0  # nobody is above the Director
    assert review.verdict == Verdict.APPROVE and review.payload["forced"] and review.payload["decided_by"] == "director"
    report = view.last(MsgType.FINAL_REPORT)
    assert report.payload["unresolved_work_orders"] == ["W1"] and report.payload["checks_passed"] is True
    assert "closed at the review limit" in script.prompts["director_final"]
    # the review turn was shown every order with its objective, so it does not order the same work twice
    assert '"objective": "build"' in script.prompts["director_review"] and "in any wording or language" in script.prompts["director_review"]


# ---------------------------------------------------------------------------- path ownership
def test_declared_paths_overlap_by_prefix():
    assert normalize_path("./src/sim/") == "src/sim" and normalize_path("src/**") == "src"
    assert paths_overlap("src/sim", "src/sim/world.py") and paths_overlap("src/sim/world.py", "src/sim/")
    assert paths_overlap("a.py", "a.py") and not paths_overlap("src/sim", "src/simulation")
    assert shared_paths(["src/sim", "docs"], ["src/sim/world.py", "tests"]) == ["src/sim", "src/sim/world.py"]
    assert owns(["src/sim", "tests/test_sim.py"], "src/sim/world.py") and owns(["tests/test_sim.py"], "tests/test_sim.py")
    assert not owns(["src/sim/world.py"], "src/sim") and not owns(["src/sim"], "src/ui/hud.py")


def test_parts_of_a_plan_that_share_a_path_must_be_ordered():
    assert ownership_problem({"1": ([], [])}, "task") is None  # a single part needs no paths
    assert "declares no paths" in ownership_problem({"1": (["a.py"], []), "2": ([], [])}, "task")
    clash = ownership_problem({"1": (["src/sim"], []), "2": (["src/sim/world.py"], [])}, "task")
    assert "tasks 1 and 2 both change ['src/sim', 'src/sim/world.py']" in clash and "depends_on" in clash
    assert ownership_problem({"1": (["src/sim"], []), "2": (["src/sim/world.py"], ["1"])}, "task") is None
    # ordered through a third part
    assert ownership_problem({"1": (["a.py"], []), "2": (["b.py"], ["1"]), "3": (["a.py"], ["2"])}, "task") is None
    assert ownership_problem({"1": (["a.py"], []), "2": (["b.py"], [])}, "team") is None
    assert "whole repository" in ownership_problem({"1": (["."], []), "2": (["b.py"], [])}, "task")
    assert "without '..'" in ownership_problem({"1": (["../x"], []), "2": (["b.py"], [])}, "task")


async def test_a_plan_with_overlapping_tasks_is_sent_back_and_dependent_tasks_wait(repo):
    def decompose(request, step):
        if step == 0:
            return [("submit", {"tasks": [{"worker": "alice", "instructions": "model", "paths": ["sim/model.py"]},
                                          {"worker": "alice", "instructions": "use it", "paths": ["sim"]}]})]
        if step == 1:
            assert "tasks 1 and 2 both change" in request.messages[-1].content
            return [("submit", {"tasks": [{"worker": "alice", "instructions": "model", "paths": ["sim/model.py"]},
                                          {"worker": "alice", "instructions": "use it", "paths": ["sim"], "depends_on": [1]}]})]
        assert "`contracts` must state what they share" in request.messages[-1].content
        return [("submit", {"contracts": "sim/model.py: class Item(name: str, stack: int)", "tasks": [
            {"worker": "alice", "instructions": "model", "paths": ["./sim/model.py"]},
            {"worker": "alice", "instructions": "use it", "paths": ["sim/"], "depends_on": [1]},
            {"worker": "alice", "instructions": "docs", "paths": ["docs/sim.md"]}]})]

    script = Script(leader_decompose=decompose)
    rt, messenger, run, ctx = await team_run(repo, script, ownership="enforce")
    order = (await view_of(messenger, run)).last(MsgType.WORK_ORDER, work_item=TWI)
    await rt.handlers["ldr"].decompose(order)
    view = await view_of(messenger, run)
    assert "Planning rules" in script.prompts["leader_decompose"]
    plan = view.last(MsgType.TEAM_PLAN, work_item=TWI)
    # ids continue after K1 (already issued in this run); the dependency is recorded by id
    assert [(t["id"], t["paths"], t["depends_on"]) for t in plan.payload["tasks"]] == [
        ("K2", ["sim/model.py"], []), ("K3", ["sim"], ["K2"]), ("K4", ["docs/sim.md"], [])]
    issued = [e.work_item for e in view.of_type(MsgType.TASK)]
    assert f"{TWI}/K2" in issued and f"{TWI}/K4" in issued and f"{TWI}/K3" not in issued  # K3 waits for K2
    task = view.last(MsgType.TASK, work_item=f"{TWI}/K2")
    assert task.payload["paths"] == ["sim/model.py"] and "class Item" in task.payload["contracts"]
    # everything issued is approved, but the plan is not delivered while a task still waits
    for k in ("K1", "K2", "K4"):
        await rt.send(run, MsgType.REVIEW, LDR, WKR, work_item=f"{TWI}/{k}", payload={"verdict": "APPROVE", "comments": "ok"})
    await rt.handlers["ldr"].maybe_submit(ctx, LDR, TWI)
    assert (await view_of(messenger, run)).last(MsgType.SUBMISSION, work_item=TWI) is None
    # K2 was merged meanwhile: K3 is issued and starts from the team branch as it is now
    team_branch = naming.team_branch(run, TWI)
    head = await rt.git.commit_file(team_branch, "sim/model.py", "class Item: ...\n", "K2")
    await rt.handlers["ldr"].dispatch_tasks(ctx, LDR, TWI)
    view = await view_of(messenger, run)
    k3 = view.last(MsgType.TASK, work_item=f"{TWI}/K3")
    assert k3 is not None and await rt.git.rev(k3.branch) == head
    # a later plan (feedback) never reuses an id, issued or not
    script.turns["leader_decompose"] = {"tasks": [{"worker": "alice", "instructions": "fix", "paths": ["sim/model.py"]}]}
    await rt.handlers["ldr"].decompose(order, feedback={"comments": "fix"})
    assert (await view_of(messenger, run)).last(MsgType.TEAM_PLAN, work_item=TWI).payload["tasks"][0]["id"] == "K5"


async def test_a_worker_cannot_submit_changes_outside_the_paths_of_its_task(repo):
    """What the Worker wrote or changed outside its paths is refused, by name. What a command of its left there
    is not its change: it is removed and the submission says so.

    The third test run stopped on this for fourteen hours. CMake asked the Zig compiler to write to ``-``, Zig
    created a file of that name in the worktree, and every submission of a Worker that had never touched it was
    refused with "outside the paths of this task ['docs/qa/REPORT.md']: ['-']". The Worker read that as its
    own report being outside and reverted the report, six attempts in a row."""
    worktree: list[Path] = []

    def execute(request, step):
        if step == 0:
            (worktree[0] / "-").write_text("# 1 CXX-DetectStdlib.h\n")  # by-products of a build command
            (worktree[0] / "Testing" / "Temporary").mkdir(parents=True)
            (worktree[0] / "Testing" / "Temporary" / "LastTest.log").write_text("ok\n")
            return [("write_file", {"path": "sim/model.py", "content": "class Item: ...\n"}),
                    ("write_file", {"path": "docs/CHANGELOG.md", "content": "mine\n"}),
                    ("delete_file", {"path": "README.md"})]
        if step == 1:
            return [("submit", {"summary": "done", "files_changed": ["sim/model.py"]})]
        if step == 2:
            refusal = request.messages[-1].content
            # the files to undo come first and by name; the Worker's own path is named as what not to revert
            assert refusal.index("`README.md`") < refusal.index("Do not revert the files inside your paths (sim)")
            assert "`docs/CHANGELOG.md`" in refusal and "revert_file" in refusal
            assert "sim/model.py" not in refusal and "`-`" not in refusal and "LastTest.log" not in refusal
            return [("revert_file", {"path": "docs/CHANGELOG.md"}), ("revert_file", {"path": "README.md"})]
        return [("submit", {"summary": "done", "files_changed": ["sim/model.py"], "notes": "CHANGELOG needs an entry"})]

    script = Script(worker_execute=execute)
    rt, messenger, run, ctx = await team_run(repo, script, ownership="enforce")
    branch = naming.worker_branch(run, KWI, "alice")
    worktree.append(await rt.git.ensure_worktree(branch))
    task = await rt.send(run, MsgType.TASK, LDR, WKR, work_item=KWI, branch=branch,
                         payload={"instructions": "write the model", "kind": "work", "paths": ["sim"],
                                  "contracts": "class Item(name, stack)"})
    await rt.handlers["wkr"].execute(task)
    view = await view_of(messenger, run)
    done = view.last(MsgType.SUBMISSION, work_item=KWI)
    assert done.payload["notes"] == "CHANGELOG needs an entry"
    assert (await rt.git.out("show", "--name-only", "--format=", done.payload["commit"])).split() == ["sim/model.py"]
    assert done.payload["byproducts_removed"] == ["-", "Testing/Temporary/LastTest.log"]
    assert not (worktree[0] / "-").exists() and not (worktree[0] / "Testing" / "Temporary" / "LastTest.log").exists()
    assert await rt.git.changed_files(worktree[0]) == []
    assert "Paths you own" in script.prompts["worker_execute"] and "class Item(name, stack)" in script.prompts["worker_execute"]
    # resolving a conflict is not bound to the task's paths: the files of the other side are its subject
    script.turns["worker_execute"] = lambda request, step: (
        [("write_file", {"path": "other/x.py", "content": "y = 2\n"})] if step == 0 else [("submit", {"summary": "merged"})])
    conflict = await rt.send(run, MsgType.TASK, LDR, WKR, work_item=KWI, branch=branch,
                             payload={"kind": "conflict", "conflicts": [], "instructions": "resolve", "paths": ["sim"]})
    await rt.handlers["wkr"].execute(conflict)
    assert "other/x.py" in await rt.git.out("show", "--name-only", "--format=", branch)


async def test_a_reviewer_sees_which_commands_the_worker_really_ran_and_every_role_knows_what_a_worker_can_run(repo):
    """In the third test run a Leader asked a Worker for the output of `git status --porcelain` and `git rev-parse
    HEAD`. Both were refused by the allow-list, and the Worker said so. The Leader answered "there is no allow-list
    that blocks these commands", and the next submission quoted both outputs, made up. The Leader approved them as
    "now addressed" and the Manager as "now real". Neither knew what a Worker can run, and neither was shown what
    it had run."""
    def execute(request, step):
        if step == 0:
            return [("run_command", {"command": "python3 -c print(6*7)"}),
                    ("run_command", {"command": "git status --porcelain"}),
                    ("run_command", {"command": "python3 -c pass && git rev-parse HEAD"}),
                    ("write_file", {"path": "a.py", "content": "x = 1\n"})]
        refused = [m.content for m in request.messages[-4:]]
        assert refused[0].startswith("exit code 0\n42") and "command not in the allow-list" in refused[1]
        assert "shell operators are not allowed" in refused[2]
        return [("submit", {"summary": "done; git status --porcelain: (empty)", "files_changed": ["a.py"],
                            "tests_run": ["python3 -c print(6*7)", "git status --porcelain"]})]

    systems: dict[str, str] = {}

    def review(request, step):
        systems["leader_review"] = request.system
        return [("submit", {"verdict": "REJECT", "comments": "git status was never run"})]

    def worker(request, step):
        systems["worker_execute"] = request.system
        return execute(request, step)

    script = Script(worker_execute=worker, leader_review=review)
    rt, messenger, run, ctx = await team_run(repo, script)
    rt.cfg.tools.allowed_commands = ["python3 -c"]
    task = (await view_of(messenger, run)).last(MsgType.TASK, work_item=KWI)
    await rt.handlers["wkr"].execute(task)
    done = (await view_of(messenger, run)).last(MsgType.SUBMISSION, work_item=KWI)
    assert done.payload["commands_recorded"] == [
        "python3 -c print(6*7) -> exit code 0",
        "git status --porcelain -> refused, not run: command not in the allow-list",
        "python3 -c pass && git rev-parse HEAD -> refused, not run: shell operators are not allowed; pass a single command"]
    assert done.payload["tests_run"] == ["python3 -c print(6*7)", "git status --porcelain"]  # its own account, as given
    await rt.handlers["ldr"].on_worker_submission(done)
    review_prompt = script.prompts["leader_review"]
    account, record = review_prompt.split("Commands the worker ran in this round, as the runtime recorded them")
    assert "Submission (the worker's own account)" in account and "commands_recorded" not in account
    assert "git status --porcelain -> refused, not run" in record and "was not produced by running it" in record
    # every role is told what a Worker can run: the one that writes the task and the one that reviews the result
    assert set(systems) == {"worker_execute", "leader_review"}
    for system in systems.values():
        assert "What a Worker can run: its `run_command` tool accepts only commands that begin with one of `python3 -c`." in system
        assert "no `git`" in system and "trust that record" in system
    # a submission of an earlier version carries no record: the review has no such section
    old = submission(run, naming.worker_branch(run, KWI, "alice"))
    assert "commands_recorded" not in old.payload
    await rt.handlers["ldr"].on_worker_submission(old)
    assert "as the runtime recorded them" not in script.prompts["leader_review"]
    # a long turn: the last commands are shown and what was left out is said
    from src.orchestration.team import MAX_COMMANDS, recorded_commands
    many = recorded_commands([{"command": f"ctest -R t{i}", "outcome": "exit code 0"} for i in range(MAX_COMMANDS + 5)])
    assert many[0] == "(5 earlier commands left out)" and many[1].startswith("ctest -R t5 ->") and len(many) == MAX_COMMANDS + 1
    assert recorded_commands([]) == []


async def test_a_reviewer_or_an_arbiter_can_let_a_worker_change_a_file_outside_the_paths_of_its_task(repo):
    """In the third test run a task named `src/render/world_renderer.cpp` as its paths and, in its contracts, an
    assertion to add to a test file. The Worker fixed the renderer and reported that the test file was outside its
    paths. The Leader rejected that twice; the Manager ruled twice with binding instructions to edit the test file
    ("there is no technical restriction preventing edits"). There was: the runtime refused that change each time.
    A ruling could say what to do and could not make it possible."""
    assert usable_paths(["./tests/test_model.py", "docs/", "`sim/a.py`", "tests/test_model.py", "../x", "/etc/passwd",
                         ".git/config", "", 7]) == ["tests/test_model.py", "docs", "sim/a.py", "7"]
    assert usable_paths(None) == [] and usable_paths("tests") == []

    def execute(request, step):
        prompt = request.messages[0].content
        if "tests/test_model.py" not in prompt.split("Instructions")[0] + prompt.split("Paths you own")[1][:200]:
            # first round: only `sim` is the Worker's; the change the task also asks for is refused and undone
            if step == 0:
                return [("write_file", {"path": "sim/model.py", "content": "class Item: ...\n"}),
                        ("write_file", {"path": "tests/test_model.py", "content": "assert True\n"})]
            if step == 1:
                return [("submit", {"summary": "done", "files_changed": ["sim/model.py", "tests/test_model.py"]})]
            if step == 2:
                assert "`tests/test_model.py`" in request.messages[-1].content
                return [("revert_file", {"path": "tests/test_model.py"})]
            return [("submit", {"summary": "model done", "notes": "the assertion in tests/test_model.py is outside my paths"})]
        # second round: the Leader added the file
        if step == 0:
            return [("write_file", {"path": "tests/test_model.py", "content": "assert True\n"}),
                    ("write_file", {"path": "docs/notes.md", "content": "still not mine\n"})]
        if step == 1:
            return [("submit", {"summary": "with the assertion"})]
        if step == 2:
            assert "`docs/notes.md`" in request.messages[-1].content and "tests/test_model.py" not in request.messages[-1].content.split("Do not revert")[0]
            return [("revert_file", {"path": "docs/notes.md"})]
        return [("submit", {"summary": "with the assertion"})]

    seen: dict[str, str] = {}

    def review(request, step):
        seen["system"] = request.system
        return [("submit", {"verdict": "FEEDBACK", "comments": "add the assertion to tests/test_model.py",
                            "add_paths": ["tests/test_model.py", "../outside", "/etc/passwd", ".git/hooks"]})]

    script = Script(worker_execute=execute, leader_review=review)
    rt, messenger, run, ctx = await team_run(repo, script, ownership="enforce")
    branch = naming.worker_branch(run, KWI, "alice")
    task = await rt.send(run, MsgType.TASK, LDR, WKR, work_item=KWI, branch=branch,
                         payload={"instructions": "write the model and assert it in tests/test_model.py", "kind": "work",
                                  "paths": ["sim"]})
    await rt.handlers["wkr"].execute(task)
    first = (await view_of(messenger, run)).last(MsgType.SUBMISSION, work_item=KWI)
    assert (await rt.git.out("show", "--name-only", "--format=", first.payload["commit"])).split() == ["sim/model.py"]
    await rt.handlers["ldr"].on_worker_submission(first)
    view = await view_of(messenger, run)
    feedback = view.last(MsgType.REVIEW, work_item=KWI)
    assert feedback.payload["add_paths"] == ["tests/test_model.py"]  # what is no path of the repository is left out
    assert task_paths(view, KWI) == ["sim", "tests/test_model.py"]
    assert "Paths the worker may change (the runtime refuses a submission that changes anything else" in script.prompts["leader_review"]
    assert "What a Worker can change: when its task names `paths`, only files inside them." in seen["system"]
    await rt.handlers["wkr"].execute(feedback)
    second = (await view_of(messenger, run)).last(MsgType.SUBMISSION, work_item=KWI)
    assert "tests/test_model.py" in (await rt.git.out("show", "--name-only", "--format=", second.payload["commit"])).split()
    assert "docs/notes.md" not in await rt.git.out("ls-tree", "-r", "--name-only", second.payload["commit"])
    assert "sim" in script.prompts["worker_execute"] and "tests/test_model.py" in script.prompts["worker_execute"].split("Paths you own")[1][:200]

    # a rejection restarts the task: the new attempt carries the task's paths and everything that was added
    script.turns["leader_review"] = {"verdict": "REJECT", "comments": "wrong approach; document it in docs/notes.md",
                                     "add_paths": ["docs/notes.md", "sim"]}
    await rt.handlers["ldr"].on_worker_submission(second)
    view = await view_of(messenger, run)
    rejected = view.last(MsgType.REVIEW, work_item=KWI)
    assert rejected.verdict == Verdict.REJECT and rejected.payload["add_paths"] == ["docs/notes.md"]  # `sim` was the task's already
    again = view.last(MsgType.TASK, work_item=KWI)
    assert again.summary.startswith("Redo from scratch") and again.payload["paths"] == ["sim", "tests/test_model.py", "docs/notes.md"]
    assert task_paths(view, KWI) == ["sim", "tests/test_model.py", "docs/notes.md"]

    # at the round limit the superior rules, and its ruling can add a path too
    script.turns["leader_review"] = FEEDBACK
    script.turns["arbitrate"] = {"decision": "revise", "instructions": "read the rate from assets/balance.cfg",
                                 "add_paths": ["assets/balance.cfg"]}
    await spend_rounds(rt, run, LDR, WKR, KWI)
    await rt.handlers["ldr"].on_worker_submission(submission(run, branch))
    view = await view_of(messenger, run)
    assert "Paths the submitter may change" in script.prompts["arbitrate"] and "docs/notes.md" in script.prompts["arbitrate"]
    ruled = view.last(MsgType.REVIEW, work_item=KWI)
    assert ruled.verdict == Verdict.FEEDBACK and ruled.summary.startswith(f"Binding instructions from {MGR}")
    assert ruled.payload["add_paths"] == ["assets/balance.cfg"]
    assert task_paths(view, KWI) == ["sim", "tests/test_model.py", "docs/notes.md", "assets/balance.cfg"]


async def test_a_task_without_paths_is_not_restricted_by_paths_a_reviewer_adds(repo):
    script = Script(leader_review={"verdict": "FEEDBACK", "comments": "also fix b.py", "add_paths": ["b.py"]})
    rt, messenger, run, ctx = await team_run(repo, script, ownership="enforce")
    await rt.handlers["ldr"].on_worker_submission(submission(run, naming.worker_branch(run, KWI, "alice")))
    view = await view_of(messenger, run)
    review = view.last(MsgType.REVIEW, work_item=KWI)
    assert review.verdict == Verdict.FEEDBACK and "add_paths" not in review.payload and task_paths(view, KWI) == []
    assert "Paths the worker may change" not in script.prompts["leader_review"]


async def test_the_worktree_of_a_task_goes_when_its_result_is_merged_and_old_ones_are_swept_at_a_start(repo):
    """A run of the third test was in its fourth day with a worktree for each of its 205 tasks, every one holding
    a C++ build of its own: 10 GB on a disk with 11 GB left. Worktrees were removed when a run ended."""
    def execute(request, step):
        if step == 0:
            return [("write_file", {"path": "a.py", "content": "x = 1\n"})]
        return [("submit", {"summary": "a.py written", "files_changed": ["a.py"]})]

    script = Script(worker_execute=execute, leader_review={"verdict": "APPROVE", "comments": "ok"})
    rt, messenger, run, ctx = await team_run(repo, script)
    branch = naming.worker_branch(run, KWI, "alice")
    task = (await view_of(messenger, run)).last(MsgType.TASK, work_item=KWI)
    await rt.handlers["wkr"].execute(task)
    tree = rt.git.worktree_path(branch)
    (tree / "build").mkdir()
    (tree / "build" / "big.o").write_bytes(bytes(1000))  # what a build leaves, untracked
    assert tree.is_dir() and await rt.git.worktree_of(branch) == tree
    done = (await view_of(messenger, run)).last(MsgType.SUBMISSION, work_item=KWI)
    await rt.handlers["ldr"].on_worker_submission(done)
    view = await view_of(messenger, run)
    assert view.last(MsgType.MERGE_NOTICE, work_item=KWI) is not None and view.is_approved(KWI)
    assert not tree.exists() and await rt.git.worktree_of(branch) is None  # the tree is gone ...
    assert await rt.git.rev(branch) == done.payload["commit"]  # ... the branch and its work are not
    assert "a.py" in await rt.git.out("ls-tree", "-r", "--name-only", naming.team_branch(run, TWI))
    assert (await rt.git.ensure_worktree(branch) / "a.py").read_text() == "x = 1\n"  # and a tree is made again when needed

    # what an earlier process left: the worktrees of merged branches go, the one of work in progress stays
    other = naming.worker_branch(run, f"{TWI}/K2", "alice")
    await rt.git.create_branch(other, naming.team_branch(run, TWI))
    open_tree = await rt.git.ensure_worktree(other)
    assert tree.is_dir() and open_tree.is_dir()
    assert await rt.sweep_merged_worktrees(run, await view_of(messenger, run)) == 1
    assert not tree.exists() and open_tree.is_dir() and await rt.git.worktree_of(other) == open_tree
    assert await rt.sweep_merged_worktrees(run, await view_of(messenger, run)) == 0
    # a worktree that cannot be removed is no reason to fail a review: it is a cache of its branch
    async def broken(branch):
        raise OSError("device busy")

    rt.git.remove_worktree = broken
    await rt.release_worktree(other)
    assert open_tree.is_dir()


async def test_changed_files_and_revert_file_cover_new_changed_deleted_and_renamed_files(repo):
    rt, _, _, _ = build_runtime(repo, lambda *_: None)
    (repo / "keep.py").write_text("x = 1\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "keep", cwd=repo)
    (repo / "keep.py").write_text("x = 2\n")
    (repo / "new dir").mkdir()
    (repo / "new dir" / "n.py").write_text("n = 1\n")
    (repo / "README.md").unlink()
    assert await rt.git.changed_files(repo) == ["README.md", "keep.py", "new dir/n.py"]
    box = ToolBox("wkr:x", fs_tools(repo, writable=True))
    assert "reverted keep.py" in await box.call("revert_file", {"path": "keep.py"})
    assert "removed new dir/n.py" in await box.call("revert_file", {"path": "new dir/n.py"})
    assert "reverted README.md" in await box.call("revert_file", {"path": "README.md"})
    assert await rt.git.changed_files(repo) == [] and (repo / "keep.py").read_text() == "x = 1\n"
    assert "does not exist" in await box.call("revert_file", {"path": "never.py"})
    sh("git", "mv", "keep.py", "moved.py", cwd=repo)
    assert await rt.git.changed_files(repo) == ["keep.py", "moved.py"]  # a rename counts under both names


# ---------------------------------------------------------------------------- conflicts
async def test_a_resolved_conflict_is_merged_without_a_second_review_turn(repo):
    script = Script(leader_review={"verdict": "APPROVE", "comments": "fine"})
    rt, messenger, run, ctx = await team_run(repo, script)
    team_branch, branch = naming.team_branch(run, TWI), naming.worker_branch(run, KWI, "alice")
    await rt.git.commit_file(branch, "calc.py", "def add(a, b):\n    return a + b\n", "K1")
    await rt.send(run, MsgType.TASK, LDR, WKR, work_item=KWI, branch=branch,
                  payload={"kind": "conflict", "conflicts": ["calc.py"], "instructions": "resolve"})
    await rt.handlers["ldr"].on_worker_submission(submission(run, branch))
    view = await view_of(messenger, run)
    assert script.count("leader_review") == 0  # it was approved before the conflict
    review = view.last(MsgType.REVIEW, work_item=KWI)
    assert review.verdict == Verdict.APPROVE and "Conflict resolved" in review.summary
    assert await rt.git.is_ancestor(branch, team_branch)
    assert view.last(MsgType.SUBMISSION, work_item=TWI) is not None  # the only task is done: the team delivers


async def test_a_conflict_that_keeps_coming_back_restarts_the_task_on_the_current_team_branch(repo):
    script = Script(leader_review={"verdict": "APPROVE", "comments": "fine"})
    rt, messenger, run, ctx = await team_run(repo, script)
    team_branch, branch = naming.team_branch(run, TWI), naming.worker_branch(run, KWI, "alice")
    await rt.git.commit_file(branch, "calc.py", "mine = 1\n", "K1")
    await rt.git.commit_file(team_branch, "calc.py", "theirs = 2\n", "K2 landed first")
    # the first approval meets the conflict: the review turn's spend rides on the conflict task
    await rt.handlers["ldr"].on_worker_submission(submission(run, branch))
    view = await view_of(messenger, run)
    conflict = view.last(MsgType.TASK, work_item=KWI)
    assert conflict.payload["kind"] == "conflict" and conflict.payload["conflicts"] == ["calc.py"]
    assert conflict.usage is not None and conflict.usage.usd > 0 and view.total_usage().usd == conflict.usage.usd
    for _ in range(2):  # two more rounds went the same way
        await rt.send(run, MsgType.TASK, LDR, WKR, work_item=KWI, branch=branch,
                      payload={"kind": "conflict", "conflicts": ["calc.py"], "instructions": "resolve"})
    # the worker resolves it in its tree, and meanwhile yet another task lands on the team branch
    tree = await rt.git.ensure_worktree(branch)
    (tree / "calc.py").write_text("mine = 3\n")
    await rt.git.commit_all(tree, "resolved", "adw wkr")
    team_head = await rt.git.commit_file(team_branch, "calc.py", "theirs = 4\n", "K3 landed first")
    await rt.handlers["ldr"].on_worker_submission(submission(run, branch))
    view = await view_of(messenger, run)
    review = view.last(MsgType.REVIEW, work_item=KWI)
    assert review.verdict == Verdict.REJECT and "conflict" in review.payload
    assert view.attempt_rounds(KWI, LDR) == (0, 0, 0)  # not a quality reject
    redo = view.last(MsgType.TASK, work_item=KWI)
    assert redo.payload["kind"] == "work" and redo.payload["instructions"] == "write a.py" and "3 resolution rounds" in redo.payload["note"]
    assert await rt.git.rev(branch) == team_head  # restarted on what the team branch is now
    assert view.of_type(MsgType.ESCALATION)[-1].payload["conflict_rounds"] == 3


async def test_with_a_limit_of_zero_a_conflict_that_keeps_coming_back_is_handed_back_for_resolution(repo):
    script = Script(leader_review={"verdict": "APPROVE", "comments": "fine"})
    rt, messenger, run, ctx = await team_run(repo, script)
    rt.cfg.workflow.max_feedback_rounds = 0
    team_branch, branch = naming.team_branch(run, TWI), naming.worker_branch(run, KWI, "alice")
    await rt.git.commit_file(branch, "calc.py", "mine = 1\n", "K1")
    team_head = await rt.git.commit_file(team_branch, "calc.py", "theirs = 2\n", "K2 landed first")
    for _ in range(5):  # more conflict rounds than the default limit of 3
        await rt.send(run, MsgType.TASK, LDR, WKR, work_item=KWI, branch=branch,
                      payload={"kind": "conflict", "conflicts": ["calc.py"], "instructions": "resolve"})
    await rt.handlers["ldr"].on_worker_submission(submission(run, branch))
    view = await view_of(messenger, run)
    last = view.last(MsgType.TASK, work_item=KWI)
    assert last.payload["kind"] == "conflict" and last.payload["conflicts"] == ["calc.py"]
    assert view.of_type(MsgType.ESCALATION) == [] and view.of_type(MsgType.REVIEW) == []
    assert await rt.git.rev(team_branch) == team_head and await rt.git.rev(branch) != team_head  # no restart


async def test_the_contracts_of_the_levels_above_reach_the_teams_and_the_workers(repo):
    """PR #14 review: the division's contracts stopped at the department. Two departments that must agree on one
    interface only meet at merge time unless every team and worker below gets that contract as well."""
    assert join_contracts(" a ", None, "", "b", "a") == "a\n\nb"
    rt, messenger, run, ctx = await team_run(repo, Script())
    await rt.send(run, MsgType.WORK_ORDER, "div:engineering", MGR, work_item=WI,
                  payload={"objective": "o", "contracts": "save file: JSON, schema v1 (agreed with qa)"})
    plan = await rt.send(run, MsgType.PLAN, "pln:develop", MGR, work_item=WI, payload={
        "summary": "s", "steps": ["x"], "contracts": "sim.Item(name, stack)", "assignments": [
            {"team": "ui", "objective": "hud", "paths": ["ui"]}]})
    await rt.send(run, MsgType.REVIEW, MGR, "pln:develop", work_item=WI, reply_to=plan.id,
                  payload={"verdict": "APPROVE", "comments": "ok", "scope": "plan"})
    await rt.handlers["mgr"].dispatch_teams(ctx, MGR, WI)
    ui = (await view_of(messenger, run)).last(MsgType.WORK_ORDER, work_item=f"{WI}/ui")
    assert ui.payload["contracts"] == "save file: JSON, schema v1 (agreed with qa)\n\nsim.Item(name, stack)"

    await rt.send(run, MsgType.TEAM_PLAN, "ldr:develop/ui", "log", work_item=f"{WI}/ui", payload={
        "contracts": "ui/hud.py: draw(state)", "tasks": [
            {"id": "K1", "worker": "ula", "instructions": "hud", "paths": ["ui"], "depends_on": []}]})
    await rt.handlers["ldr"].dispatch_tasks(ctx, "ldr:develop/ui", f"{WI}/ui")
    task = (await view_of(messenger, run)).last(MsgType.TASK, work_item=f"{WI}/ui/K1")
    assert task.payload["contracts"] == ("save file: JSON, schema v1 (agreed with qa)\n\nsim.Item(name, stack)"
                                         "\n\nui/hud.py: draw(state)")


# ---------------------------------------------------------------------------- departments and work orders
async def test_teams_are_issued_in_dependency_order_and_again_after_a_rejection(repo):
    rt, messenger, run, ctx = await team_run(repo, Script())
    plan = await rt.send(run, MsgType.PLAN, "pln:develop", MGR, work_item=WI, payload={
        "summary": "s", "steps": ["x"], "contracts": "sim.Item(name, stack)", "assignments": [
            {"team": "core", "objective": "model", "paths": ["sim"]},
            {"team": "ui", "objective": "hud", "paths": ["ui", "sim/api.py"], "depends_on": ["core"]}]})
    await rt.send(run, MsgType.REVIEW, MGR, "pln:develop", work_item=WI, reply_to=plan.id,
                  payload={"verdict": "APPROVE", "comments": "ok", "scope": "plan"})
    mgr = rt.handlers["mgr"]
    before = len((await view_of(messenger, run)).of_type(MsgType.WORK_ORDER))
    await mgr.dispatch_teams(ctx, MGR, WI)
    view = await view_of(messenger, run)
    assert len(view.of_type(MsgType.WORK_ORDER)) == before  # core was issued by the fixture; ui waits for it
    await rt.send(run, MsgType.REVIEW, MGR, LDR, work_item=TWI, payload={"verdict": "APPROVE", "comments": "ok"})
    await mgr.dispatch_teams(ctx, MGR, WI)
    view = await view_of(messenger, run)
    ui = view.last(MsgType.WORK_ORDER, work_item=f"{WI}/ui")
    assert ui is not None and ui.payload["paths"] == ["ui", "sim/api.py"] and ui.payload["contracts"] == "sim.Item(name, stack)"
    await mgr.maybe_submit(ctx, MGR, WI)
    assert (await view_of(messenger, run)).last(MsgType.SUBMISSION, work_item=WI) is None  # ui has not delivered
    await rt.send(run, MsgType.REVIEW, MGR, "ldr:develop/ui", work_item=f"{WI}/ui", payload={"verdict": "APPROVE", "comments": "ok"})
    await rt.send(run, MsgType.WORK_ORDER, "div:engineering", MGR, work_item=WI, payload={"objective": "o"})
    await mgr.maybe_submit(ctx, MGR, WI)
    assert (await view_of(messenger, run)).last(MsgType.SUBMISSION, work_item=WI) is not None
    # the division rejects the department result: a new round on the reset branch, in the same order
    reject = await rt.send(run, MsgType.REVIEW, "div:engineering", MGR, work_item=WI,
                           payload={"verdict": "REJECT", "comments": "wrong item model"})
    await mgr.on_superior_review(reject)
    view = await view_of(messenger, run)
    again = [e for e in view.of_type(MsgType.WORK_ORDER) if e.work_item and e.work_item.startswith(WI + "/")][-1]
    assert again.work_item == TWI and "wrong item model" in again.payload["note"]
    assert sum(1 for e in view.of_type(MsgType.WORK_ORDER) if e.work_item == f"{WI}/ui") == 1  # ui waits for core again
    await rt.send(run, MsgType.REVIEW, MGR, LDR, work_item=TWI, payload={"verdict": "APPROVE", "comments": "ok"})
    await mgr.dispatch_teams(ctx, MGR, WI)
    view = await view_of(messenger, run)
    assert sum(1 for e in view.of_type(MsgType.WORK_ORDER) if e.work_item == f"{WI}/ui") == 2
    await mgr.maybe_submit(ctx, MGR, WI)  # ui's approval is from the round before the rejection: it does not count
    assert sum(1 for e in (await view_of(messenger, run)).of_type(MsgType.SUBMISSION) if e.work_item == WI) == 1


async def test_work_orders_on_the_same_paths_are_not_in_progress_together(repo):
    rt, messenger, run, ctx = await team_run(repo, Script(), ownership="enforce")
    head = ctx.org.division_head("engineering")
    await rt.send(run, MsgType.DISPATCH_PLAN, "director", "log", payload={"work_orders": [
        {"id": "W4", "division": "engineering", "objective": "fix recipes", "depends_on": [], "paths": ["game/recipes.py", "tests"]},
        {"id": "W6", "division": "engineering", "objective": "fix recipes again", "depends_on": [], "paths": ["game"]},
        {"id": "W7", "division": "governance", "objective": "docs", "depends_on": [], "paths": ["docs"]}]})
    director = rt.handlers["director"]
    await director.schedule(ctx)
    issued = lambda view: [e.work_item for e in view.of_type(MsgType.WORK_ORDER) if e.sender == "director"]  # noqa: E731
    assert issued(await view_of(messenger, run)) == ["W4", "W7"]  # W6 shares game/recipes.py with W4
    await director.schedule(ctx)
    assert issued(await view_of(messenger, run)) == ["W4", "W7"]
    await rt.send(run, MsgType.REVIEW, "director", head, work_item="W4", payload={"verdict": "APPROVE", "comments": "ok"})
    await director.schedule(ctx)
    assert issued(await view_of(messenger, run)) == ["W4", "W7", "W6"]


async def test_failing_final_checks_are_ordered_to_be_fixed_before_the_run_reports(repo):
    script = Script(director_final={"title": "t", "summary": "The checks fail.", "details": "d", "risks": []})
    rt, messenger, run, ctx = await team_run(repo, script)
    rt.cfg.tools.allowed_commands = ["false"]
    head = ctx.org.division_head("engineering")
    await rt.send(run, MsgType.DISPATCH_PLAN, "director", "log", payload={"check_commands": ["false"], "work_orders": [
        {"id": "W1", "division": "engineering", "objective": "build", "depends_on": []}]})
    await rt.send(run, MsgType.WORK_ORDER, "director", head, work_item="W1", payload={"objective": "build"})
    await rt.send(run, MsgType.REVIEW, "director", head, work_item="W1", payload={"verdict": "APPROVE", "comments": "ok"})
    director = rt.handlers["director"]
    await director.schedule(ctx)
    view = await view_of(messenger, run)
    fix = view.of_type(MsgType.DISPATCH_PLAN)[-1]
    order = fix.payload["work_orders"][0]
    assert fix.payload["kind"] == "check_fix" and order["id"] == "W2" and order["division"] == "engineering"
    assert "$ false\nexit code 1" in order["objective"] and "do not delete, skip or weaken a test" in order["objective"]
    assert order["acceptance_criteria"] == ["`false` exits with 0 on the run branch"]
    assert view.last(MsgType.WORK_ORDER, work_item="W2") is not None and not view.finished
    # the fix is approved but the check still fails: a second order goes out, the last one
    await rt.send(run, MsgType.REVIEW, "director", head, work_item="W2", payload={"verdict": "APPROVE", "comments": "ok"})
    await director.schedule(ctx)
    view = await view_of(messenger, run)
    assert view.last(MsgType.WORK_ORDER, work_item="W3") is not None and not view.finished
    assert view.of_type(MsgType.DISPATCH_PLAN)[-1].summary == "final checks failed (1 of them): fix round 2 of 2"
    # the rounds are spent: the run ends and says so
    await rt.send(run, MsgType.REVIEW, "director", head, work_item="W3", payload={"verdict": "APPROVE", "comments": "ok"})
    await director.schedule(ctx)
    view = await view_of(messenger, run)
    report = view.last(MsgType.FINAL_REPORT)
    assert report is not None and report.payload["checks_passed"] is False and report.payload["checks"][0]["exit_code"] == 1
    assert len([p for p in view.of_type(MsgType.DISPATCH_PLAN) if p.payload.get("kind") == "check_fix"]) == 2


async def test_the_director_names_the_final_checks_and_a_command_a_worker_cannot_run_is_sent_back(repo):
    def dispatch(request, step):
        orders = [{"id": "W1", "division": "engineering", "objective": "build", "depends_on": []}]
        if step == 0:
            return [("submit", {"work_orders": orders, "check_commands": [
                "python3 -c pass", "make test", "python3 -c pass && rm -rf build", "python3 -c 'unbalanced"]})]
        problem = request.messages[-1].content
        assert "check_commands must be single commands without shell operators" in problem and "['python3 -c']" in problem
        assert "not accepted: ['make test', 'python3 -c pass && rm -rf build', \"python3 -c 'unbalanced\"]" in problem
        return [("submit", {"work_orders": orders, "check_commands": ["python3 -c pass", "python3 -c pass"]})]

    script = Script(director_dispatch=dispatch)
    rt, messenger, run, ctx = await team_run(repo, script)
    rt.cfg.tools.allowed_commands = ["python3 -c"]
    assessment = Envelope(run=run, type=MsgType.ORG_ASSESSMENT, sender="hr", to="director", payload={"sufficient": True})
    await rt.handlers["director"].on_org_assessment(assessment)
    assert "## Final checks" in script.prompts["director_dispatch"]
    assert "begins with one of ['python3 -c']" in script.prompts["director_dispatch"]
    plan = (await view_of(messenger, run)).last(MsgType.DISPATCH_PLAN)
    assert plan.payload["check_commands"] == ["python3 -c pass"]  # recorded once, with the plan
    assert [w["id"] for w in plan.payload["work_orders"]] == ["W1"]


def test_the_final_checks_of_a_run_are_those_of_its_dispatch_plan():
    def view(*payloads) -> RunView:
        return RunView(StoredMessage(envelope=_env(MsgType.DISPATCH_PLAN, "director", "log", None, **p), message_id=str(i))
                       for i, p in enumerate(payloads))

    follow_up, fix = {"work_orders": []}, {"work_orders": [], "kind": "check_fix"}
    assert planned_checks(view({"work_orders": [], "check_commands": ["pytest -q"]}, follow_up, fix)) == ["pytest -q"]
    assert planned_checks(view({"work_orders": [], "check_commands": []}, follow_up)) == []
    assert planned_checks(view(follow_up)) == []  # a plan recorded before the plans carried the commands
    assert planned_checks(view()) == []


async def test_a_final_check_that_cannot_be_run_is_reported_and_no_fix_is_ordered_for_it(repo):
    script = Script(director_final={"title": "t", "summary": "Not verified.", "details": "d", "risks": []})
    rt, messenger, run, ctx = await team_run(repo, script)
    # the allow-list was narrowed after the plan was taken, and one allowed program is not installed
    rt.cfg.tools.allowed_commands = ["true", "adw-no-such-program"]
    head = ctx.org.division_head("engineering")
    await rt.send(run, MsgType.DISPATCH_PLAN, "director", "log", payload={
        "check_commands": ["true", "make test", "adw-no-such-program --version"],
        "work_orders": [{"id": "W1", "division": "engineering", "objective": "build", "depends_on": []}]})
    await rt.send(run, MsgType.WORK_ORDER, "director", head, work_item="W1", payload={"objective": "build"})
    await rt.send(run, MsgType.REVIEW, "director", head, work_item="W1", payload={"verdict": "APPROVE", "comments": "ok"})
    await rt.handlers["director"].schedule(ctx)
    view = await view_of(messenger, run)
    report = view.last(MsgType.FINAL_REPORT)
    assert report is not None and report.payload["checks_passed"] is False
    passed, refused, missing = report.payload["checks"]
    assert (passed["command"], passed["exit_code"]) == ("true", 0)
    assert refused["exit_code"] is None and refused["output"].startswith("not run: command not in the allow-list")
    assert missing["exit_code"] is None and missing["output"].startswith("not run: ")
    assert "not run: command not in the allow-list" in script.prompts["director_final"]
    assert [p for p in view.of_type(MsgType.DISPATCH_PLAN) if p.payload.get("kind") == "check_fix"] == []


async def test_the_fix_order_for_failing_checks_never_goes_to_hr_while_another_division_exists(repo):
    """PR #14 review: without a ``develop`` department the order fell back to the first division of the registry,
    which is HR in the seeded organization. The runtime does not let ``develop`` go (it is a required
    department), so this takes a registry edited by hand."""
    rt, messenger, run, ctx = await team_run(repo, Script())
    fix_division = rt.handlers["director"]._fix_division
    assert ctx.org.divisions[0].id == "hr" and fix_division(ctx.org) == "engineering"
    with pytest.raises(ValueError, match="required departments would be removed"):
        await rt.apply_org(ctx, lambda org: org.merge_departments(["develop"], "build", "Build", "code"), "merged")
    edited = copy.deepcopy(ctx.org)
    edited.department("develop").id = "build"
    assert not edited.has_department("develop") and fix_division(edited) not in ("hr", None)
    assert fix_division(edited) == next(d.id for d in edited.divisions if d.id != "hr")


# ---------------------------------------------------------------------- conflict reviews
def _team_review(seq: int, sender: str, payload: dict) -> StoredMessage:
    """A REVIEW of the team's work item as the ledger holds it."""
    env = Envelope(run="r1", type=MsgType.REVIEW, sender=sender, to=LDR, work_item=TWI, payload=payload)
    return StoredMessage(envelope=env, message_id=str(seq))


def test_a_conflict_review_names_the_branch_to_synchronize_with_and_its_verdict():
    from src.orchestration.base import conflict_review_payload

    assert conflict_review_payload("adw/r1/_base", ["a.py"]) == {
        "verdict": "FEEDBACK", "comments": "merge conflict",
        "conflict": {"sync_ref": "adw/r1/_base", "files": ["a.py"]}}
    assert conflict_review_payload("b", [], "note", Verdict.REJECT) == {
        "verdict": "REJECT", "comments": "note", "conflict": {"sync_ref": "b", "files": []}}


def test_an_approval_that_only_failed_to_merge_is_found_again_after_the_synchronization():
    from src.orchestration.base import APPROVED_COMMENTS, AgentHandler, conflict_review_payload

    conflict = conflict_review_payload("adw/r1/_base", ["a.py"])
    approved = _team_review(1, MGR, {**conflict, APPROVED_COMMENTS: "looks right"})
    find = AgentHandler.approved_before_conflict
    assert APPROVED_COMMENTS == "approved_comments"  # a payload key of the ledger: runs in progress carry it
    assert find(RunView([approved]), TWI, MGR) == "looks right"
    assert find(RunView([approved]), TWI, "mgr:other") is None and find(RunView([approved]), WI, MGR) is None
    assert find(RunView([_team_review(1, MGR, conflict)]), TWI, MGR) is None  # the conflict came before a review
    quality = _team_review(2, MGR, {"verdict": "FEEDBACK", "comments": "rename it"})
    assert find(RunView([approved, quality]), TWI, MGR) is None  # a later review of the content replaces it
    restarted = _team_review(2, MGR, {**conflict, "verdict": "REJECT", APPROVED_COMMENTS: "looks right"})
    assert find(RunView([approved, restarted]), TWI, MGR) is None  # the restarted work is reviewed again

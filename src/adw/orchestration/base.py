"""Shared helpers for role handlers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from adw.agents.executor import Check
from adw.agents.prompting import render
from adw.agents.schemas import ArbitrationDecision
from adw.domain.address import LOG
from adw.domain.envelope import SUMMARY_CHARS, Envelope, MsgType, Usage, Verdict
from adw.domain.work import (
    ACCEPT_RULING,
    ORG_SCOPE,
    PROPOSAL_SCOPE,
    REDO_RULING,
    REVISE_RULING,
    WORK_SCOPE,
    WORK_TASK,
    RunView,
    proposal_subject,
    task_kind,
)
from adw.project import RUNTIME_OWNED_PATHS

if TYPE_CHECKING:
    from adw.orchestration.context import RunContext
    from adw.orchestration.runtime import Runtime


CONFLICT_REJECTED = "the result could not be merged after repeated synchronization; restart on the current branch"


APPROVED_COMMENTS = "approved_comments"  # in a conflict REVIEW: the comments of the approval that did not merge
RESULT_SUMMARY_CHARS = 4000  # characters of the joined results of its parts in the payload of a SUBMISSION
_CONFLICT_COMMENTS = "merge conflict"  # comments of a conflict REVIEW whose sender gives none
_GIT_DIR = ".git"  # first component of a path inside the repository's own data
_HISTORY_ENTRIES = 20  # newest messages of a work item that ``history_of`` returns
_HISTORY_WHOLE = 2  # newest entries of a history whose payload strings are kept whole
_HISTORY_CHARS = 800  # characters kept of a summary, and of a payload string of an older entry


def conflict_review_payload(sync_ref: str, files: list[str], comments: str = _CONFLICT_COMMENTS,
                            verdict: Verdict = Verdict.FEEDBACK) -> dict[str, Any]:
    """The review of a result that cannot be merged. As a FEEDBACK it sends the submitter down the
    conflict-resolution path; as a REJECT it restarts the work. The ``conflict`` key is a contract:
    ``RunView.review_rounds`` does not count such reviews as feedback rounds, and the Leader turns a FEEDBACK
    into a ConflictResolution task with ``sync_ref`` merged into the worker's tree."""
    return {"verdict": verdict.value, "comments": comments, "conflict": {"sync_ref": sync_ref, "files": files}}


def usable_paths(paths: Any) -> list[str]:
    """Paths a reviewer or an arbiter added to a task (``add_paths``), as the scope check can use them: relative,
    inside the repository, not the runtime's own files. What is none of that is left out."""
    out: list[str] = []
    for raw in paths if isinstance(paths, list) else []:
        path = str(raw).strip().strip("`").rstrip("/")
        while path.startswith("./"):
            path = path[2:]
        parts = path.split("/")
        if (not path or path.startswith("/") or ".." in parts or parts[0] == _GIT_DIR
                or path in RUNTIME_OWNED_PATHS):
            continue
        if path not in out:
            out.append(path)
    return out


def task_paths(view: RunView, work_item: str) -> list[str]:
    """The paths a Worker may change for a task now: those of the task as it was last issued, and every path a
    reviewer or an arbiter has added since (``add_paths`` of a REVIEW). ``[]`` for a task without paths: nothing
    is enforced for it, and adding paths must not start to.

    In the third test run a task named one file as its paths and, in its contracts, an assertion to add to
    another. The Worker fixed the first and reported that it could not touch the second. Its Leader rejected
    that, the Manager ruled twice with "binding instructions" to edit the second file ("there is no technical
    restriction"), and each time the runtime refused the change the ruling demanded: a ruling could say what to
    do and could not make it possible."""
    task = view.last(MsgType.TASK, work_item=work_item)
    if task is None or task_kind(task) != WORK_TASK:
        return []
    paths = [str(p) for p in task.payload.get("paths") or []]
    if not paths:
        return []
    for e in view.for_item(work_item):
        if e.type == MsgType.REVIEW:
            paths += [p for p in usable_paths(e.payload.get("add_paths")) if p not in paths]
    return paths


@dataclass
class Ruling:
    """A reviewer's verdict after the round limits were applied (``AgentHandler.enforce_limits``)."""

    verdict: Verdict
    comments: str
    usage: Usage | None = None  # the spend the REVIEW message still has to carry (None: already recorded)
    forced: bool = False  # taken at the review limit although the reviewer did not approve it
    decided_by: str | None = None  # who decided at the limit (the reviewer itself, or its superior)
    add_paths: list[str] = field(default_factory=list)  # paths the superior added to the task with its ruling

    @property
    def extra(self) -> dict[str, Any]:
        """Payload keys for the REVIEW: reports and the final report tell forced approvals from real ones."""
        return {"forced": True, "decided_by": self.decided_by} if self.forced else {}


def routing_check(children: list[str], label: str) -> Check:
    """Validate a ``FeedbackRouting`` decision: every target must be one of ``children`` and there must be at
    least one. ``label`` names the child kind in the error the model gets back ("teams", "departments")."""
    async def check(r: Any) -> str | None:
        bad = [t.child for t in r.targets if t.child not in children]
        return f"unknown {label} {bad}; valid: {children}" if bad or not r.targets else None
    return check


class AgentHandler:
    def __init__(self, rt: Runtime):
        self.rt = rt

    async def handle(self, env: Envelope) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def ctx(self, env: Envelope) -> RunContext:
        return await self.rt.context(env.run)

    async def view(self, env: Envelope) -> RunView:
        return await self.rt.view(env.run)

    @staticmethod
    def approved_before_conflict(view: RunView, work_item: str, reviewer: str) -> Any:
        """The comments of ``reviewer``'s approval of ``work_item`` that only failed to merge: its last REVIEW is
        the conflict FEEDBACK that carries them. None when the resubmission needs a review turn."""
        mine = view.last(MsgType.REVIEW, work_item=work_item, sender=reviewer)
        if mine is None or "conflict" not in mine.payload or mine.verdict != Verdict.FEEDBACK:
            return None
        return mine.payload.get(APPROVED_COMMENTS)

    async def conflict_review(self, env: Envelope, view: RunView, work_item: str, reviewer: str, sync_ref: str,
                              files: list[str], *, comments: str = _CONFLICT_COMMENTS, escalate_to: str = LOG,
                              extra: dict[str, Any] | None = None, usage: Usage | None = None) -> Verdict:
        """Answer a submission that cannot be merged. Normally a FEEDBACK carrying ``conflict`` (the submitter
        synchronizes with ``sync_ref`` and resubmits; not a quality round). The loop is bounded like quality
        rounds: once ``max_feedback_rounds`` conflict rounds were issued on this work item (another branch keeps
        landing first, or the synchronization keeps failing) the submission is REJECTed with an ESCALATION, so
        the submitter restarts on the current ``sync_ref`` instead of burning turns until the budget is gone.

        ``usage`` is the spend of the review turn that preceded the merge attempt (the merge-race path): the
        ledger is the only cost record, so it rides on the REVIEW sent here or the budget never sees it."""
        rounds = view.review_rounds(work_item, reviewer, conflicts=True)
        if rounds >= self.rt.cfg.workflow.max_feedback_rounds:
            note = (f"Merge conflict with {sync_ref} persisted through {rounds} synchronization rounds "
                    f"(files: {files}); rejected so the work restarts on the current {sync_ref}")
            await self.rt.send(env.run, MsgType.ESCALATION, reviewer, escalate_to, work_item=work_item,
                               reply_to=env.id, summary=note,
                               payload={"open_issues": note, "scope": WORK_SCOPE, "conflict_rounds": rounds})
            # The conflict marker stays on this REJECT: review_rounds classifies by it, and a REJECT caused by a
            # merge race must not count as a quality REJECT (two of them would turn the Manager's next real
            # REJECT into an "accepted with open issues" APPROVE in enforce_limits). Nothing acts on the marker
            # of a REJECT: the Leader waits for the reissued work order, on_superior_review returns on REJECT.
            await self.rt.send(env.run, MsgType.REVIEW, reviewer, env.sender, work_item=work_item, reply_to=env.id,
                               usage=usage, summary=note[:SUMMARY_CHARS],
                               payload={**conflict_review_payload(sync_ref, files, note, Verdict.REJECT),
                                        **(extra or {})})
            return Verdict.REJECT
        await self.rt.send(env.run, MsgType.REVIEW, reviewer, env.sender, work_item=work_item, reply_to=env.id,
                           usage=usage, summary=f"Merge conflict with {sync_ref} in {files}"[:SUMMARY_CHARS],
                           payload={**conflict_review_payload(sync_ref, files, comments), **(extra or {})})
        return Verdict.FEEDBACK

    async def enforce_limits(self, env: Envelope, view: RunView, work_item: str | None, reviewer: str,
                             verdict: Verdict, comments: str, scope: str = WORK_SCOPE,
                             escalate_to: str = LOG, *, usage: Usage | None = None, superior: str | None = None,
                             required_changes: list[str] | None = None, inspect: str | None = None,
                             needed: bool = False) -> Ruling:
        """Bound review loops without turning a verdict into its opposite silently.

        Below the limits the reviewer's verdict stands. At the limit (``workflow.max_feedback_rounds`` FEEDBACK
        rounds in the current attempt, ``workflow.max_rejects`` REJECTs on the item):

        - a review of work with a ``superior``: the superior rules in one turn (``_arbitrate``): accept the
          submission as it is, send binding instructions and one more set of rounds (``revise``, once per
          attempt), or restart the work (``redo``, while rejects are left). The second test run accepted 277
          submissions at this point on its own, among them reviews that said "Do not merge"; the superior
          then rejected the merged result and the same work order went out again, round after round.
        - a review of work without a superior (the Director), or when neither revise nor redo is left: accepted
          with the open issues, marked ``forced`` so the final report lists the item as unresolved.
        - a plan: taken as it is (the result is reviewed again when it is delivered).
        - a proposal for a new team or worker, or an organization change: declined (REJECT). Nothing is
          created or changed that its reviewer did not approve.
        - a proposal the work cannot go on without (``needed``: the first worker of a team, the first team of
          a department): accepted with the open issues, marked ``forced``. Declining it leaves nobody to do
          the work, the proposer can only propose again, and that loop would end at the budget alone. For the
          same reason its REJECTs are counted over every proposal of the work item, not per proposed id: a
          new name must not start the count again.

        ``usage`` is the spend of the review turn: it comes back on the ``Ruling`` for the REVIEW to carry,
        unless a superior was consulted, in which case it is recorded on the ESCALATION that precedes the
        ruling (if the superior's turn hits a usage limit, the review turn's spend is not lost with it).
        ``workflow.review_limit_action: accept`` keeps the former behaviour (every scope is accepted)."""
        wf = self.rt.cfg.workflow
        if verdict == Verdict.APPROVE:
            return Ruling(verdict, comments, usage)
        legacy = wf.accepts_at_review_limit
        if scope == WORK_SCOPE and not legacy:
            feedbacks, rejects, revises = view.attempt_rounds(work_item, reviewer)
        else:
            subject = proposal_subject(env) if scope == PROPOSAL_SCOPE else None
            feedbacks = view.review_rounds(work_item, reviewer, scope, Verdict.FEEDBACK, subject=subject)
            rejects = view.review_rounds(work_item, reviewer, scope, Verdict.REJECT,
                                         subject=None if needed else subject)
            revises = 0
        exceeded = (verdict == Verdict.FEEDBACK and feedbacks >= wf.max_feedback_rounds) or (
            verdict == Verdict.REJECT and rejects >= wf.max_rejects
        )
        if not exceeded:
            return Ruling(verdict, comments, usage)
        rounds = f"{feedbacks} feedback / {rejects} reject rounds"
        if scope in (PROPOSAL_SCOPE, ORG_SCOPE) and not legacy and not needed:
            note = f"Review limit reached ({rounds}). Not approved: {comments}"
            await self.rt.send(env.run, MsgType.ESCALATION, reviewer, escalate_to, work_item=work_item,
                               reply_to=env.id, summary=note,
                               payload={"open_issues": comments, "scope": scope, "declined": True})
            return Ruling(Verdict.REJECT, note, usage, decided_by=reviewer)
        options = ([REVISE_RULING] if revises < 1 else []) + (
            [REDO_RULING] if rejects < wf.max_rejects else [])
        if scope != WORK_SCOPE or legacy or superior is None or not options:
            note = f"Review limit reached ({rounds}). Accepted with open issues: {comments}"
            await self.rt.send(env.run, MsgType.ESCALATION, reviewer, escalate_to, work_item=work_item,
                               reply_to=env.id, summary=note,
                               payload={"open_issues": comments, "scope": scope, "forced": True})
            return Ruling(Verdict.APPROVE, note, usage, forced=True, decided_by=reviewer)
        return await self._arbitrate(env, view, work_item or "", reviewer, superior, verdict, comments,
                                     required_changes or [], options, rounds, usage, inspect)

    async def _arbitrate(self, env: Envelope, view: RunView, work_item: str, reviewer: str, superior: str,
                         verdict: Verdict, comments: str, required_changes: list[str], options: list[str],
                         rounds: str, usage: Usage | None, inspect: str | None) -> Ruling:
        """One turn of the reviewer's superior that ends a review at its round limit (see ``enforce_limits``)."""
        ctx = await self.rt.context(env.run)
        escalation = await self.rt.send(
            env.run, MsgType.ESCALATION, reviewer, LOG, work_item=work_item, reply_to=env.id, usage=usage,
            summary=f"Review limit reached ({rounds}); {superior} decides. Reviewer's verdict: {verdict.value}: "
                    f"{comments}",
            payload={"open_issues": comments, "scope": WORK_SCOPE, "arbitration": True, "superior": superior,
                     "verdict": verdict.value, "required_changes": required_changes})
        asked = view.last(MsgType.WORK_ORDER, work_item=work_item) or view.last(MsgType.TASK, work_item=work_item)
        allowed = [ACCEPT_RULING, *options]
        prompt = render(f"The review of {work_item} reached its round limit ({rounds}) without an approval. You "
                        f"are the superior of the reviewer ({reviewer}). End the disagreement with one decision.", [
            ("What was asked", asked.payload if asked else None),
            ("The submission under review", env.payload),
            ("The reviewer's last verdict", {"verdict": verdict.value, "comments": comments,
                                             "required_changes": required_changes}),
            ("The rounds so far", history_of(view, work_item, (MsgType.SUBMISSION, MsgType.REVIEW))),
            ("Paths the submitter may change (the runtime refuses a submission that changes anything else; when "
             "your instructions need another file, list it in `add_paths`)", task_paths(view, work_item) or None),
            ("How to inspect the work", inspect),
            ("Your decision", f"One of {allowed}.\n"
                              "- accept: the submission is good enough for what was asked, or what is left is "
                              "minor; it is merged as it is and the open issues are recorded.\n"
                              + ("- revise: the work is close but the rounds went in circles; give the complete, "
                                 "concrete steps that settle it (they bind both sides) and the submitter gets one "
                                 "more set of rounds.\n" if REVISE_RULING in options else "")
                              + ("- redo: the approach is wrong; the work is discarded and restarted with your "
                                 "instructions.\n" if REDO_RULING in options else "")
                              + "Decide from the work itself, not from the number of rounds."),
        ])

        async def check(decision: ArbitrationDecision) -> str | None:
            if decision.decision not in allowed:
                return f"decision must be one of {allowed}"
            if decision.decision != ACCEPT_RULING and not decision.instructions.strip():
                return "give the instructions the submitter must follow"
            return None

        decision, spent = await self.rt.llm(ctx, superior, "arbitrate", prompt, ArbitrationDecision,
                                            work_item=work_item, check=check)
        ruled = f"{decision.decision}: {decision.instructions or decision.rationale}"
        await self.rt.send(env.run, MsgType.ARBITRATION, superior, LOG, work_item=work_item,
                           reply_to=escalation.id, usage=spent, summary=ruled[:SUMMARY_CHARS],
                           payload={"decision": decision.decision, "instructions": decision.instructions,
                                    "rationale": decision.rationale, "reviewer": reviewer, "submission": env.id})
        if decision.decision == ACCEPT_RULING:
            return Ruling(Verdict.APPROVE,
                          f"Accepted by {superior} at the review limit ({rounds}). Open issues: "
                          f"{decision.instructions or comments}", forced=True, decided_by=superior)
        added = usable_paths(decision.add_paths)
        if decision.decision == REVISE_RULING:
            return Ruling(Verdict.FEEDBACK,
                          f"Binding instructions from {superior} (the review reached its round limit; do exactly "
                          f"this, it settles the earlier comments):\n{decision.instructions}", decided_by=superior,
                          add_paths=added)
        return Ruling(Verdict.REJECT, f"{superior} decided to restart this work: {decision.instructions}",
                      decided_by=superior, add_paths=added)


def history_of(view: RunView, work_item: str, types: tuple[MsgType, ...] | None = None) -> list[dict]:
    """Compact transcript of a work item for prompts."""
    out = []
    for e in view.for_item(work_item):
        if types and e.type not in types:
            continue
        out.append({"type": e.type.value, "from": e.sender, "to": e.to, "summary": e.summary[:_HISTORY_CHARS],
                    "payload": {k: v for k, v in e.payload.items() if k not in ("plan",)}})
    out = out[-_HISTORY_ENTRIES:]
    # Older rounds are context, not the subject: their long payload strings (comments, summaries) are cut
    # like the summaries, so the prompt of a task with many rounds does not grow by whole payloads per round.
    for entry in out[:-_HISTORY_WHOLE]:
        entry["payload"] = {k: (v[:_HISTORY_CHARS] + "…" if isinstance(v, str) and len(v) > _HISTORY_CHARS
                                else v)
                            for k, v in entry["payload"].items()}
    return out

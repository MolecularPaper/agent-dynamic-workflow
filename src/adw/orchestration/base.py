"""Shared helpers for role handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from adw.agents.executor import Check
from adw.domain.envelope import Envelope, MsgType, Usage, Verdict
from adw.domain.work import WORK_SCOPE, RunView, proposal_subject

if TYPE_CHECKING:
    from adw.orchestration.context import RunContext
    from adw.orchestration.runtime import Runtime


CONFLICT_REJECTED = "the result could not be merged after repeated synchronization; restart on the current branch"


def conflict_review_payload(sync_ref: str, files: list[str], comments: str = "merge conflict") -> dict[str, Any]:
    """The FEEDBACK review that sends a submitter down the conflict-resolution path. The ``conflict`` key is a
    contract: ``RunView.review_rounds`` does not count such reviews as feedback rounds, and the Leader turns
    it into a ConflictResolution task with ``sync_ref`` merged into the worker's tree."""
    return {"verdict": Verdict.FEEDBACK.value, "comments": comments, "conflict": {"sync_ref": sync_ref, "files": files}}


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

    async def conflict_review(self, env: Envelope, view: RunView, work_item: str, reviewer: str, sync_ref: str,
                              files: list[str], *, comments: str = "merge conflict", escalate_to: str = "log",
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
                               usage=usage, summary=note[:1500],
                               payload={**conflict_review_payload(sync_ref, files, note),
                                        "verdict": Verdict.REJECT.value, **(extra or {})})
            return Verdict.REJECT
        await self.rt.send(env.run, MsgType.REVIEW, reviewer, env.sender, work_item=work_item, reply_to=env.id,
                           usage=usage, summary=f"Merge conflict with {sync_ref} in {files}"[:1500],
                           payload={**conflict_review_payload(sync_ref, files, comments), **(extra or {})})
        return Verdict.FEEDBACK

    async def enforce_limits(self, env: Envelope, view: RunView, work_item: str | None, reviewer: str,
                             verdict: Verdict, comments: str, scope: str = "work",
                             escalate_to: str = "log") -> tuple[Verdict, str]:
        """Bound review loops: after the configured number of rounds the work is accepted with a note
        and the superior is informed with an ESCALATION message."""
        wf = self.rt.cfg.workflow
        if verdict == Verdict.APPROVE:
            return verdict, comments
        subject = proposal_subject(env) if scope == "proposal" else None
        feedbacks = view.review_rounds(work_item, reviewer, scope, Verdict.FEEDBACK, subject=subject)
        rejects = view.review_rounds(work_item, reviewer, scope, Verdict.REJECT, subject=subject)
        exceeded = (verdict == Verdict.FEEDBACK and feedbacks >= wf.max_feedback_rounds) or (
            verdict == Verdict.REJECT and rejects >= wf.max_rejects
        )
        if not exceeded:
            return verdict, comments
        note = (f"Review limit reached ({feedbacks} feedback / {rejects} reject rounds). "
                f"Accepted with open issues: {comments}")
        await self.rt.send(env.run, MsgType.ESCALATION, reviewer, escalate_to, work_item=work_item,
                           reply_to=env.id, summary=note, payload={"open_issues": comments, "scope": scope})
        return Verdict.APPROVE, note


def history_of(view: RunView, work_item: str, types: tuple[MsgType, ...] | None = None) -> list[dict]:
    """Compact transcript of a work item for prompts."""
    out = []
    for e in view.for_item(work_item):
        if types and e.type not in types:
            continue
        out.append({"type": e.type.value, "from": e.sender, "to": e.to, "summary": e.summary[:800],
                    "payload": {k: v for k, v in e.payload.items() if k not in ("plan",)}})
    out = out[-20:]
    # Older rounds are context, not the subject: their long payload strings (comments, summaries) are cut
    # like the summaries, so the prompt of a task with many rounds does not grow by whole payloads per round.
    for entry in out[:-2]:
        entry["payload"] = {k: (v[:800] + "…" if isinstance(v, str) and len(v) > 800 else v)
                            for k, v in entry["payload"].items()}
    return out

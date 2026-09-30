"""Shared helpers for role handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from adw.domain.envelope import Envelope, MsgType, Verdict
from adw.domain.work import RunView, proposal_subject

if TYPE_CHECKING:
    from adw.orchestration.context import RunContext
    from adw.orchestration.runtime import Runtime


class AgentHandler:
    def __init__(self, rt: Runtime):
        self.rt = rt

    async def handle(self, env: Envelope) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def ctx(self, env: Envelope) -> RunContext:
        return await self.rt.context(env.run)

    async def view(self, env: Envelope) -> RunView:
        return await self.rt.view(env.run)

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

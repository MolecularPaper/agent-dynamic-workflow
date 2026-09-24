"""Work-item identifiers and the transcript view used to derive workflow state.

State is never stored separately: every handler derives what it needs from the
messenger transcript (``RunView``) and from git.

Work item ids are hierarchical:
    W1                      division work order (Director → Division)
    W1/develop              department work order (Division → Manager)
    W1/develop/backend      team work order (Manager → Leader)
    W1/develop/backend/K1   worker task (Leader → Worker)
"""

from __future__ import annotations

from collections.abc import Iterable

from adw.domain.envelope import Envelope, MsgType, StoredMessage, Usage, Verdict

STATE_TYPES = frozenset({MsgType.WORK_ORDER, MsgType.TASK, MsgType.SUBMISSION, MsgType.REVIEW})


def depth(work_item: str) -> int:
    return work_item.count("/") + 1


def parent(work_item: str) -> str | None:
    return work_item.rsplit("/", 1)[0] if "/" in work_item else None


class RunView:
    """Read-only projection over the messenger transcript of one run."""

    def __init__(self, messages: Iterable[StoredMessage]):
        self.messages = list(messages)
        self.envelopes = [m.envelope for m in self.messages]
        self._by_id = {e.id: e for e in self.envelopes}

    # ----- generic queries ---------------------------------------------------------
    def get(self, env_id: str) -> Envelope | None:
        return self._by_id.get(env_id)

    def of_type(self, *types: MsgType) -> list[Envelope]:
        return [e for e in self.envelopes if e.type in types]

    def first(self, msg_type: MsgType) -> Envelope | None:
        found = self.of_type(msg_type)
        return found[0] if found else None

    def last(self, msg_type: MsgType, **match: object) -> Envelope | None:
        for env in reversed(self.envelopes):
            if env.type == msg_type and all(getattr(env, k) == v for k, v in match.items()):
                return env
        return None

    def replies_to(self, env_id: str) -> list[Envelope]:
        return [e for e in self.envelopes if e.reply_to == env_id]

    def for_item(self, work_item: str) -> list[Envelope]:
        return [e for e in self.envelopes if e.work_item == work_item]

    # ----- work item state -----------------------------------------------------------
    def latest_state(self, work_item: str) -> Envelope | None:
        for env in reversed(self.envelopes):
            if env.work_item == work_item and env.type in STATE_TYPES:
                return env
        return None

    def is_approved(self, work_item: str) -> bool:
        env = self.latest_state(work_item)
        return env is not None and env.type == MsgType.REVIEW and env.verdict == Verdict.APPROVE

    def is_issued(self, work_item: str) -> bool:
        return any(
            e.work_item == work_item and e.type in (MsgType.WORK_ORDER, MsgType.TASK) for e in self.envelopes
        )

    def children(self, work_item: str) -> list[str]:
        """Issued direct children of ``work_item`` in issue order."""
        prefix = work_item + "/"
        seen: list[str] = []
        for env in self.envelopes:
            wi = env.work_item
            if (
                wi
                and wi.startswith(prefix)
                and depth(wi) == depth(work_item) + 1
                and env.type in (MsgType.WORK_ORDER, MsgType.TASK)
                and wi not in seen
            ):
                seen.append(wi)
        return seen

    def count(self, work_item: str, msg_type: MsgType, verdict: Verdict | None = None) -> int:
        return sum(
            1
            for e in self.envelopes
            if e.work_item == work_item and e.type == msg_type and (verdict is None or e.verdict == verdict)
        )

    def review_rounds(self, work_item: str, reviewer: str) -> int:
        """Number of non-approving reviews ``reviewer`` issued on ``work_item``."""
        return sum(
            1
            for e in self.envelopes
            if e.work_item == work_item
            and e.type == MsgType.REVIEW
            and e.sender == reviewer
            and e.verdict in (Verdict.FEEDBACK, Verdict.REJECT)
        )

    # ----- run level ---------------------------------------------------------------
    @property
    def directive(self) -> Envelope | None:
        return self.first(MsgType.DIRECTIVE)

    @property
    def cancelled(self) -> bool:
        return any(e.type == MsgType.CANCEL for e in self.envelopes)

    @property
    def finished(self) -> bool:
        return any(e.type == MsgType.FINAL_REPORT for e in self.envelopes)

    def total_usage(self) -> Usage:
        total = Usage()
        for env in self.envelopes:
            if env.usage:
                total = total + env.usage
        return total

    def approved_budget_increase(self) -> float:
        return sum(float(e.payload.get("approve_budget_usd", 0) or 0) for e in self.of_type(MsgType.ANSWER))

    def unacked_actionable(self) -> list[StoredMessage]:
        return [m for m in self.messages if not m.acked and not m.envelope.is_passive]

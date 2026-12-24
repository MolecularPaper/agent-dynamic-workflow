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
from typing import Any

from src.domain.address import RUNTIME
from src.domain.envelope import Envelope, MsgType, StoredMessage, Usage, Verdict

_ITEM_SEPARATOR = "/"  # between the ids of a work item id
_DEPARTMENT_LEVEL = 1  # index of the department's id in ``item_path``
_STATE_TYPES = frozenset({MsgType.WORK_ORDER, MsgType.TASK, MsgType.SUBMISSION, MsgType.REVIEW})

# REVIEW envelopes carry payload["scope"]: "work" (default) reviews a submission and changes the
# work item's state; "plan", "proposal" and "org" reviews do not.
WORK_SCOPE = "work"
PLAN_SCOPE = "plan"  # a Manager's review of its Planner's plan
PROPOSAL_SCOPE = "proposal"  # a review of a TEAM_PROPOSAL or a WORKER_PROPOSAL
ORG_SCOPE = "org"  # the Director's review of HR's ORG_PROPOSAL

# TASK envelopes carry payload["kind"]: "work" (default) is a task of the team's plan; a "conflict" task has
# the Worker resolve a merge that failed, a "sync" task has it take in the team branch before it goes on.
WORK_TASK = "work"
CONFLICT_TASK = "conflict"
SYNC_TASK = "sync"

# ARBITRATION envelopes carry payload["decision"]: what the superior ruled when a reviewer's rounds were spent.
ACCEPT_RULING = "accept"  # the work is taken as it is
REVISE_RULING = "revise"  # one more set of feedback rounds, with binding instructions
REDO_RULING = "redo"  # the attempt is discarded and the item is issued again

# QUESTION envelopes carry payload["kind"].
CLARIFICATION_QUESTION = "clarification"  # the Director needs the directive made clearer (default)
BUDGET_QUESTION = "budget"  # the run's budget is spent; the answer may raise it

# Records the runtime writes itself carry payload["kind"]. Of an ERROR:
HANDLER_ERROR = "handler"  # a failed attempt at the message: retried a bounded number of times, then a dead letter
PROVIDER_ERROR = "provider"  # the provider of the recipient failed: the message waits for it or for another model
# Of a STATUS:
REDELIVER_STATUS = "redeliver"  # the operator had a dead letter dispatched again
REASSIGN_STATUS = "reassign"  # agents were moved off a blocked model
USAGE_LIMIT_PAUSE = "usage_limit"  # a provider waits for a plan's usage limit to reset
RETRY_PAUSE = "retry"  # a provider waits out a cooldown after it kept failing
PAUSE_KINDS = (USAGE_LIMIT_PAUSE, RETRY_PAUSE)  # the kinds that record a provider pause
LIMIT_LIFTED = "usage_limit_lifted"  # the operator ended a usage-limit pause before its time


def scope_of(env: Envelope) -> str:
    return str(env.payload.get("scope", WORK_SCOPE))


def task_kind(env: Envelope) -> str:
    return env.payload.get("kind", WORK_TASK)


def proposal_subject(env: Envelope) -> str | None:
    """The team or worker id a TEAM_PROPOSAL / WORKER_PROPOSAL is about."""
    value = env.payload.get("worker") or env.payload.get("team")
    return str(value) if value else None


def is_state_event(env: Envelope) -> bool:
    return env.type in _STATE_TYPES and (env.type != MsgType.REVIEW or scope_of(env) == WORK_SCOPE)


def item_path(work_item: str) -> list[str]:
    """``["W1", "develop", "backend", "K1"]`` for ``W1/develop/backend/K1``: the ids from the root item down."""
    return work_item.split(_ITEM_SEPARATOR)


def child_item(work_item: str, child_id: str) -> str:
    """``W1/develop/backend`` for ``W1/develop`` and ``backend``."""
    return f"{work_item}{_ITEM_SEPARATOR}{child_id}"


def parent_item(work_item: str) -> str:
    """``W1/develop`` for ``W1/develop/backend``; a root item is returned as it is."""
    return work_item.rsplit(_ITEM_SEPARATOR, 1)[0]


def root_item(work_item: str) -> str:
    """``W1`` for ``W1/develop/backend``: the division work order the item belongs to."""
    return item_path(work_item)[0]


def department_of(work_item: str) -> str:
    """``develop`` for ``W1/develop/backend``: the department the item is issued to. IndexError for a root item."""
    return item_path(work_item)[_DEPARTMENT_LEVEL]


def leaf_id(work_item: str) -> str:
    """``backend`` for ``W1/develop/backend``: the id of the item within its parent."""
    return item_path(work_item)[-1]


def is_root_item(work_item: str) -> bool:
    return _ITEM_SEPARATOR not in work_item


def is_below(work_item: str, ancestor: str) -> bool:
    """True for an item under ``ancestor`` at any depth; an item is not below itself."""
    return work_item.startswith(ancestor + _ITEM_SEPARATOR)


def depth(work_item: str) -> int:
    """1 for a root item, one more for each level below it."""
    return len(item_path(work_item))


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
            if env.work_item == work_item and is_state_event(env):
                return env
        return None

    def latest_states(self) -> dict[str, Envelope]:
        """``latest_state`` of every work item in one pass: the per-item scan is O(N) and the dashboard
        and the status document list every item, which made them O(items x N) on long runs."""
        out: dict[str, Envelope] = {}
        for env in self.envelopes:
            if env.work_item and is_state_event(env):
                out[env.work_item] = env
        return out

    def issued_items(self) -> list[Envelope]:
        """The first WORK_ORDER or TASK of every work item, in issue order (the status document, the dashboard
        and the run detail all list the items this way)."""
        out: list[Envelope] = []
        seen: set[str] = set()
        for env in self.envelopes:
            wi = env.work_item
            if wi and wi not in seen and env.type in (MsgType.WORK_ORDER, MsgType.TASK):
                seen.add(wi)
                out.append(env)
        return out

    def open_questions(self, *, kind: str | None = None) -> list[Envelope]:
        """QUESTIONs without a reply (to anyone), optionally only those of ``payload.kind``."""
        return [q for q in self.of_type(MsgType.QUESTION)
                if (kind is None or q.payload.get("kind") == kind) and not self.replies_to(q.id)]

    def is_approved(self, work_item: str) -> bool:
        env = self.latest_state(work_item)
        return env is not None and env.type == MsgType.REVIEW and env.verdict == Verdict.APPROVE

    def is_issued(self, work_item: str) -> bool:
        return any(
            e.work_item == work_item and e.type in (MsgType.WORK_ORDER, MsgType.TASK) for e in self.envelopes
        )

    def children(self, work_item: str) -> list[str]:
        """Issued direct children of ``work_item`` in issue order."""
        seen: list[str] = []
        for env in self.envelopes:
            wi = env.work_item
            if (
                wi
                and is_below(wi, work_item)
                and depth(wi) == depth(work_item) + 1
                and env.type in (MsgType.WORK_ORDER, MsgType.TASK)
                and wi not in seen
            ):
                seen.append(wi)
        return seen

    def review_rounds(self, work_item: str | None, reviewer: str, scope: str = WORK_SCOPE,
                      verdict: Verdict | None = None, subject: str | None = None, *, conflicts: bool = False) -> int:
        """Number of non-approving reviews ``reviewer`` issued on ``work_item`` in ``scope``.

        Merge-conflict notices (``payload.conflict``) are synchronization requests, not quality rounds: they are
        left out by default and counted on their own with ``conflicts=True`` (the conflict loop has its own
        bound, ``AgentHandler.conflict_review``). With ``subject`` (a proposed team or worker id) only the
        reviews of that proposal count: a team proposes several workers under one work item, and one worker's
        rounds must not exhaust another's."""
        wanted = (verdict,) if verdict else (Verdict.FEEDBACK, Verdict.REJECT)
        rounds = 0
        for e in self.envelopes:
            if (e.work_item != work_item or e.type != MsgType.REVIEW or e.sender != reviewer
                    or scope_of(e) != scope or e.verdict not in wanted or ("conflict" in e.payload) != conflicts):
                continue
            if subject is not None:
                proposal = self.get(e.reply_to) if e.reply_to else None
                if proposal is None or proposal_subject(proposal) != subject:
                    continue
            rounds += 1
        return rounds

    def attempt_rounds(self, work_item: str | None, reviewer: str) -> tuple[int, int, int]:
        """``(feedback rounds of the current attempt, rejects ever, "revise" rulings of the current attempt)``
        for the quality reviews ``reviewer`` gave on ``work_item`` (merge-conflict notices are not quality
        rounds). An attempt starts when the item is issued or re-issued and after every REJECT: the rounds a
        discarded attempt used up do not count against the next one. A superior's ``revise`` ruling gives the
        attempt one more set of feedback rounds; rejects are bounded over the whole item."""
        feedbacks = rejects = revises = 0
        for e in self.envelopes:
            if e.work_item != work_item:
                continue
            if e.type == MsgType.WORK_ORDER or (e.type == MsgType.TASK and task_kind(e) == WORK_TASK):
                feedbacks = revises = 0
            elif e.type == MsgType.ARBITRATION and e.payload.get("reviewer") == reviewer:
                if e.payload.get("decision") == REVISE_RULING:
                    feedbacks, revises = 0, revises + 1
            elif (e.type == MsgType.REVIEW and e.sender == reviewer and scope_of(e) == WORK_SCOPE
                  and "conflict" not in e.payload):
                if e.verdict == Verdict.FEEDBACK:
                    feedbacks += 1
                elif e.verdict == Verdict.REJECT:
                    rejects += 1
                    feedbacks = revises = 0
        return feedbacks, rejects, revises

    def approved_reply(self, env_id: str) -> Envelope | None:
        """The APPROVE review answering ``env_id`` (plan/proposal approvals)."""
        for e in self.replies_to(env_id):
            if e.type == MsgType.REVIEW and e.verdict == Verdict.APPROVE:
                return e
        return None

    def latest_approved(self, msg_type: MsgType, work_item: str | None) -> Envelope | None:
        for env in reversed(self.envelopes):
            if env.type == msg_type and env.work_item == work_item and self.approved_reply(env.id):
                return env
        return None

    def open_for_submission(self, work_item: str) -> bool:
        """True when the item was (re)opened and has not been submitted since."""
        state = self.latest_state(work_item)
        if state is None:
            return False
        if state.type in (MsgType.WORK_ORDER, MsgType.TASK):
            return True
        return state.type == MsgType.REVIEW and state.verdict in (Verdict.FEEDBACK, Verdict.REJECT)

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

    def failures(self) -> dict[str, dict[str, Any]]:
        """Message id -> ``{"attempts", "dead", "error", "diagnosis"}`` for the messages with failed attempts
        (the runtime's ERROR records of kind ``handler``), counted since the message's last redelivery (a runtime
        STATUS of kind ``redeliver`` starts the count again). ``diagnosis`` is the record of the problem the last
        attempt was stopped for (``Diagnosis.record``), None when the failure was not diagnosed."""
        out: dict[str, dict[str, Any]] = {}
        for e in self.envelopes:
            if e.sender != RUNTIME:
                continue
            if e.type == MsgType.STATUS and e.payload.get("kind") == REDELIVER_STATUS:
                out.pop(str(e.payload.get("message_id")), None)
            elif e.type == MsgType.ERROR and e.payload.get("kind") == HANDLER_ERROR and e.reply_to:
                entry = out.setdefault(e.reply_to, {"attempts": 0, "dead": False, "error": "", "diagnosis": None})
                entry["attempts"] += 1
                entry["dead"] = bool(e.payload.get("dead_letter"))
                entry["error"] = str(e.payload.get("error", ""))
                entry["diagnosis"] = e.payload.get("diagnosis")
        return out

    def dead_letters(self) -> list[StoredMessage]:
        """Pending messages the runtime gave up on (every attempt failed): they are never re-dispatched on
        their own, only by the operator (``Runtime.redeliver``)."""
        failed = self.failures()
        return [m for m in self.unacked_actionable() if failed.get(m.envelope.id, {}).get("dead")]

    def pending(self) -> list[StoredMessage]:
        """The messages a resume re-dispatches: unprocessed, addressed to an agent, and not a dead letter."""
        dead = {m.envelope.id for m in self.dead_letters()}
        return [m for m in self.unacked_actionable() if m.envelope.id not in dead]

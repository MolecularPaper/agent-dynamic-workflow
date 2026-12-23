"""Message envelope exchanged between agents over the messenger.

Every instruction, submission, review and proposal is one Envelope posted to the
messenger. The messenger history is the only ledger of the workflow.
"""

from __future__ import annotations

import re
import uuid
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from src.clock import utc_now
from src.domain.address import LOG, USER

SUMMARY_CHARS = 1500  # characters of an envelope's summary: what a sender keeps of a longer text
_ID_CHARS = 16  # hex characters of an envelope id
_USD_DECIMALS = 6  # a cost is rounded to this many decimals


class MsgType(StrEnum):
    DIRECTIVE = "DIRECTIVE"
    QUESTION = "QUESTION"
    ANSWER = "ANSWER"
    ORG_ASSESS_REQUEST = "ORG_ASSESS_REQUEST"
    ORG_ASSESSMENT = "ORG_ASSESSMENT"
    ORG_PROPOSAL = "ORG_PROPOSAL"
    DISPATCH_PLAN = "DISPATCH_PLAN"
    DIVISION_PLAN = "DIVISION_PLAN"
    WORK_ORDER = "WORK_ORDER"
    PLAN_REQUEST = "PLAN_REQUEST"
    PLAN = "PLAN"
    TEAM_PLAN = "TEAM_PLAN"
    TEAM_PROPOSAL = "TEAM_PROPOSAL"
    WORKER_PROPOSAL = "WORKER_PROPOSAL"
    TASK = "TASK"
    SUBMISSION = "SUBMISSION"
    REVIEW = "REVIEW"
    MERGE_NOTICE = "MERGE_NOTICE"
    ESCALATION = "ESCALATION"
    ARBITRATION = "ARBITRATION"  # a superior's decision on a review that reached its round limit (a record)
    STATUS = "STATUS"
    FINAL_REPORT = "FINAL_REPORT"
    CANCEL = "CANCEL"
    ERROR = "ERROR"


class Verdict(StrEnum):
    APPROVE = "APPROVE"
    FEEDBACK = "FEEDBACK"
    REJECT = "REJECT"


# Addresses that never have a handler: records addressed to them are informational.
PASSIVE_ADDRESSES = frozenset({USER, LOG})


class Usage(BaseModel):
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    usd: float = 0.0  # the cost at list price, whoever pays it
    # The part of ``usd`` spent on a subscription login: an estimate that nobody is billed, so the run budget
    # leaves it out. A record written before this field carries none of it.
    subscription_usd: float = 0.0

    @property
    def billed_usd(self) -> float:
        """What the run budget counts: the cost without its subscription part."""
        return round(self.usd - self.subscription_usd, _USD_DECIMALS)

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            model=self.model or other.model,
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            usd=round(self.usd + other.usd, _USD_DECIMALS),
            subscription_usd=round(self.subscription_usd + other.subscription_usd, _USD_DECIMALS),
        )


class Envelope(BaseModel):
    v: int = 1
    run: str
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:_ID_CHARS])
    type: MsgType
    sender: str
    to: str
    reply_to: str | None = None
    work_item: str | None = None
    branch: str | None = None
    summary: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    usage: Usage | None = None
    ts: str = Field(default_factory=utc_now)

    @property
    def verdict(self) -> Verdict | None:
        value = self.payload.get("verdict")
        return Verdict(value) if value else None

    @property
    def is_passive(self) -> bool:
        return self.to in PASSIVE_ADDRESSES


class StoredMessage(BaseModel):
    """An envelope as observed on the messenger, plus transport metadata."""

    envelope: Envelope
    message_id: str
    acked: bool = False


# Run ids: rYYYYMMDD-HHMMSS, since 2026-09-30 with a 4-hex suffix (orchestration/context.py::new_run_id). Forum thread names,
# git ref components and the dashboard all carry them; anything else in the runs forum is not a run.
_RUN_ID_STEM = r"r\d{8}-\d{6}"  # rYYYYMMDD-HHMMSS
_RUN_ID_PATTERN = re.compile(_RUN_ID_STEM + r"(-[0-9a-f]{4})?")
# Wider than _RUN_ID_PATTERN on purpose (a hex suffix of any length): a name of this shape is refused where it
# could be taken for a run, such as the branch of the ledger mirror, also if the suffix grows one day.
RUN_ID_LIKE = re.compile(_RUN_ID_STEM + r"(-[0-9a-f]+)?")
# What a run id may be where it becomes a file name or a git ref component (the file ledger, the traces, the
# dashboard): wider again, because those places also serve runs that an older version or a test named.
SAFE_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def is_run_id(name: str) -> bool:
    return _RUN_ID_PATTERN.fullmatch(name) is not None

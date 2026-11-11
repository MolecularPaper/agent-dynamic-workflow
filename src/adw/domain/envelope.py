"""Message envelope exchanged between agents over the messenger.

Every instruction, submission, review and proposal is one Envelope posted to the
messenger. The messenger history is the only ledger of the workflow.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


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
PASSIVE_ADDRESSES = frozenset({"user", "log"})


class Usage(BaseModel):
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    usd: float = 0.0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            model=self.model or other.model,
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            usd=round(self.usd + other.usd, 6),
        )


class Envelope(BaseModel):
    v: int = 1
    run: str
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:16])
    type: MsgType
    sender: str
    to: str
    reply_to: str | None = None
    work_item: str | None = None
    branch: str | None = None
    summary: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    usage: Usage | None = None
    ts: str = Field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))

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
RUN_ID_PATTERN = re.compile(r"r\d{8}-\d{6}(-[0-9a-f]{4})?")


def is_run_id(name: str) -> bool:
    return RUN_ID_PATTERN.fullmatch(name) is not None

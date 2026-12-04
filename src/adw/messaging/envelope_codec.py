"""Encode envelopes into messenger posts and decode them back.

A post has a human readable header plus a fenced ``adw`` JSON block. When the
JSON would push the post past the messenger's length limit, the JSON is sent as
an ``envelope.json`` attachment instead and the body states so.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from adw.domain.address import (
    KIND_DIVISION,
    KIND_LEADER,
    KIND_MANAGER,
    KIND_PLANNER,
    KIND_WORKER,
    kind_of,
    unit_of,
)
from adw.domain.envelope import Envelope

_DISCORD_CONTENT_LIMIT = 2000
ATTACHMENT_NAME = "envelope.json"
_FENCE = "```"
ENVELOPE_FENCE = _FENCE + "adw"  # opens the fenced block that carries the envelope JSON
_FENCE_SUBSTITUTE = "'''"  # stands in for a fence inside a summary
_ATTACHMENT_RESERVE = 64  # characters of the limit kept free of the summary when the envelope is attached
_ELLIPSIS = "…"
_KIND_LABELS = {KIND_DIVISION: "Division", KIND_MANAGER: "Manager", KIND_PLANNER: "Planner", KIND_LEADER: "Leader",
                KIND_WORKER: "Worker"}  # how the kind of an agent address is shown
_BLOCK_RE = re.compile(rf"{re.escape(ENVELOPE_FENCE)}\n(?P<json>.*?)\n{re.escape(_FENCE)}", re.DOTALL)


@dataclass
class EncodedPost:
    content: str
    attachments: dict[str, bytes] = field(default_factory=dict)


def display_name(address: str) -> str:
    """``ldr:develop/backend`` → ``develop/backend · Leader``."""
    kind = kind_of(address)
    if kind == address:  # a one-word address
        return address.capitalize()
    return f"{unit_of(address)} · {_KIND_LABELS.get(kind, kind)}"


def header(env: Envelope) -> str:
    wi = f" `{env.work_item}`" if env.work_item else ""
    verdict = f" **{env.payload['verdict']}**" if env.payload.get("verdict") else ""
    return f"[{display_name(env.sender)} → {display_name(env.to)}] {env.type.value}{verdict}{wi}"


def _block(data: str) -> str:
    """The fenced block ``decode`` reads the envelope from."""
    return f"{ENVELOPE_FENCE}\n{data}\n{_FENCE}"


def encode(env: Envelope, limit: int = _DISCORD_CONTENT_LIMIT) -> EncodedPost:
    head = header(env)
    # Model-written summaries must not open a fence that could be mistaken for the envelope block.
    summary = env.summary.strip().replace(_FENCE, _FENCE_SUBSTITUTE)
    data = env.model_dump_json(exclude_none=True)
    inline = f"{head}\n{summary}\n{_block(data)}" if summary else f"{head}\n{_block(data)}"
    if len(inline) <= limit:
        return EncodedPost(content=inline)
    budget = limit - len(head) - _ATTACHMENT_RESERVE
    short = summary if len(summary) <= budget else summary[: max(budget - 1, 0)] + _ELLIPSIS
    content = f"{head}\n{short}\n(envelope attached: {ATTACHMENT_NAME})"
    return EncodedPost(content=content[:limit], attachments={ATTACHMENT_NAME: data.encode("utf-8")})


def decode(content: str, attachments: dict[str, bytes] | None = None) -> Envelope | None:
    """Return the envelope carried by a post, or ``None`` for non-protocol messages."""
    if attachments and ATTACHMENT_NAME in attachments:
        try:
            return Envelope.model_validate_json(attachments[ATTACHMENT_NAME])
        except (ValueError, TypeError):
            return None
    blocks = _BLOCK_RE.findall(content or "")
    if not blocks:
        return None
    try:  # the envelope is always the last block of a post
        return Envelope.model_validate(json.loads(blocks[-1]))
    except (ValueError, TypeError):
        return None

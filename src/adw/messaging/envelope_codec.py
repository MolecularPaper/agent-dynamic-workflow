"""Encode envelopes into messenger posts and decode them back.

A post has a human readable header plus a fenced ``adw`` JSON block. When the
JSON would push the post past the messenger's length limit, the JSON is sent as
an ``envelope.json`` attachment instead and the body states so.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from adw.domain.envelope import Envelope

DISCORD_CONTENT_LIMIT = 2000
ATTACHMENT_NAME = "envelope.json"
_BLOCK_RE = re.compile(r"```adw\n(?P<json>.*?)\n```", re.DOTALL)


@dataclass
class EncodedPost:
    content: str
    attachments: dict[str, bytes] = field(default_factory=dict)


def display_name(address: str) -> str:
    """``ldr:develop/backend`` → ``develop/backend · Leader``."""
    if ":" not in address:
        return address.capitalize()
    kind, rest = address.split(":", 1)
    label = {"div": "Division", "mgr": "Manager", "pln": "Planner", "ldr": "Leader", "wkr": "Worker"}.get(kind, kind)
    return f"{rest} · {label}"


def header(env: Envelope) -> str:
    wi = f" `{env.work_item}`" if env.work_item else ""
    verdict = f" **{env.payload['verdict']}**" if env.payload.get("verdict") else ""
    return f"[{display_name(env.sender)} → {display_name(env.to)}] {env.type.value}{verdict}{wi}"


def encode(env: Envelope, limit: int = DISCORD_CONTENT_LIMIT) -> EncodedPost:
    head = header(env)
    # Model-written summaries must not open a fence that could be mistaken for the envelope block.
    summary = env.summary.strip().replace("```", "'''")
    data = env.model_dump_json(exclude_none=True)
    inline = f"{head}\n{summary}\n```adw\n{data}\n```" if summary else f"{head}\n```adw\n{data}\n```"
    if len(inline) <= limit:
        return EncodedPost(content=inline)
    budget = limit - len(head) - 64
    short = summary if len(summary) <= budget else summary[: max(budget - 1, 0)] + "…"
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

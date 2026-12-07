"""Timestamps as the ledger, the traces and the dashboard record them: UTC, ISO 8601, to the second."""

from __future__ import annotations

from datetime import UTC, datetime

_PRECISION = "seconds"


def utc_now() -> str:
    """The current time, e.g. ``2026-12-04T07:01:46+00:00``."""
    return datetime.now(UTC).isoformat(timespec=_PRECISION)


def utc_iso(epoch: float) -> str:
    """``epoch`` (seconds since 1970, as ``time.time()`` gives them) in the form of ``utc_now``."""
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec=_PRECISION)

from __future__ import annotations

import time
from datetime import UTC, datetime

from src.clock import utc_iso, utc_now


def test_timestamps_are_utc_iso_strings_to_the_second():
    assert utc_iso(0) == "1970-01-01T00:00:00+00:00"
    assert utc_iso(1796367706.75) == "2026-12-04T07:01:46+00:00"  # fractions of a second are dropped
    before = int(time.time())
    now = datetime.fromisoformat(utc_now())
    assert now.tzinfo == UTC and now.microsecond == 0
    assert before <= now.timestamp() <= time.time()

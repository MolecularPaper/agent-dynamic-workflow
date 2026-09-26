"""Async token bucket used to stay within messenger rate limits.

Discord: global 50 requests/s per bot; roughly 30 requests/min per webhook
(https://discord.com/developers/docs/topics/rate-limits). The transport also
honours 429 ``retry_after`` responses (discord.py does this internally).
"""

from __future__ import annotations

import asyncio
import time


class TokenBucket:
    def __init__(self, rate_per_sec: float, burst: int, clock=time.monotonic, sleep=asyncio.sleep):
        if rate_per_sec <= 0 or burst <= 0:
            raise ValueError("rate and burst must be positive")
        self.rate = rate_per_sec
        self.capacity = float(burst)
        self.tokens = float(burst)
        self._clock = clock
        self._sleep = sleep
        self._last = clock()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = self._clock()
        self.tokens = min(self.capacity, self.tokens + (now - self._last) * self.rate)
        self._last = now

    async def acquire(self) -> float:
        """Wait for one token; returns the seconds waited."""
        waited = 0.0
        async with self._lock:
            self._refill()
            while self.tokens < 1:
                delay = (1 - self.tokens) / self.rate
                await self._sleep(delay)
                waited += delay
                self._refill()
            self.tokens -= 1
        return waited


class RateLimiter:
    """Global bucket plus one bucket per destination key (webhook/channel)."""

    def __init__(self, global_rate: float = 45.0, global_burst: int = 45,
                 per_key_rate: float = 0.5, per_key_burst: int = 5):
        self.global_bucket = TokenBucket(global_rate, global_burst)
        self._per_key_rate = per_key_rate
        self._per_key_burst = per_key_burst
        self._buckets: dict[str, TokenBucket] = {}

    async def acquire(self, key: str) -> None:
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = TokenBucket(self._per_key_rate, self._per_key_burst)
        await bucket.acquire()
        await self.global_bucket.acquire()

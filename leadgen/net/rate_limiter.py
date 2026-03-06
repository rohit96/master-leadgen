"""Adaptive per-domain token-bucket rate limiter (async)."""
from __future__ import annotations

import asyncio
import time
import logging

logger = logging.getLogger(__name__)


class RateLimiter:
    """Token-bucket rate limiter for async code."""

    def __init__(self, max_requests: int = 60, period_seconds: float = 60.0):
        self.max_requests = max_requests
        self.period = period_seconds
        self._tokens = float(max_requests)
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_refill
            self._tokens = min(
                self.max_requests,
                self._tokens + elapsed * (self.max_requests / self.period),
            )
            self._last_refill = now

            if self._tokens < 1:
                wait_time = (1 - self._tokens) * (self.period / self.max_requests)
                logger.debug(f"Rate limiter: waiting {wait_time:.2f}s")
                await asyncio.sleep(wait_time)
                self._tokens = 0
                self._last_refill = time.monotonic()
            else:
                self._tokens -= 1


class DomainRateLimiter:
    """Manages per-domain rate limiters."""

    def __init__(self):
        self._limiters: dict[str, RateLimiter] = {}

    def get(self, domain: str, max_requests: int = 60, period: float = 60.0) -> RateLimiter:
        if domain not in self._limiters:
            self._limiters[domain] = RateLimiter(max_requests, period)
        return self._limiters[domain]

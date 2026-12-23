# utils/rate_limit.py
from __future__ import annotations

import time
from collections import deque


class RateLimiter:
    """Allow max_calls per key in any period_seconds window.

    Counts are kept in memory, so each Cloud Run instance counts separately.
    Use it to protect against accidental hammering, not as a hard quota.
    """

    def __init__(self, max_calls: int, period_seconds: float) -> None:
        self._max_calls = max_calls
        self._period_seconds = period_seconds
        self._calls: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        """Record a call for key. Return False if it is over the limit."""
        now = time.monotonic()
        self._forget_before(now - self._period_seconds)

        calls = self._calls.setdefault(key, deque())
        if len(calls) >= self._max_calls:
            return False
        calls.append(now)
        return True

    def _forget_before(self, cutoff: float) -> None:
        for calls in self._calls.values():
            while calls and calls[0] <= cutoff:
                calls.popleft()
        self._calls = {key: calls for key, calls in self._calls.items() if calls}

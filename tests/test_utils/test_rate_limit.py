from __future__ import annotations

import pytest

from utils import rate_limit
from utils.rate_limit import RateLimiter


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: now[0])
    return now


def test_each_key_has_its_own_limit(clock: list[float]) -> None:
    limiter = RateLimiter(max_calls=1, period_seconds=60)

    assert limiter.allow("a")
    assert not limiter.allow("a")
    assert limiter.allow("b")


def test_calls_are_allowed_again_after_the_period(clock: list[float]) -> None:
    limiter = RateLimiter(max_calls=1, period_seconds=60)
    limiter.allow("a")

    clock[0] += 60

    assert limiter.allow("a")

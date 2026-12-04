"""Unit tests for Redis rate limiting."""

from __future__ import annotations

import pytest
from app.core.exceptions import RateLimitExceededError
from app.core.rate_limit import RateLimiter
from fakeredis.aioredis import FakeRedis


@pytest.mark.asyncio
async def test_user_rate_limit_enforced(fake_redis: FakeRedis) -> None:
    limiter = RateLimiter(fake_redis)
    await limiter.enforce_user_search(101, limit_per_minute=2)
    await limiter.enforce_user_search(101, limit_per_minute=2)
    with pytest.raises(RateLimitExceededError):
        await limiter.enforce_user_search(101, limit_per_minute=2)

    # Independent user still allowed
    await limiter.enforce_user_search(202, limit_per_minute=2)

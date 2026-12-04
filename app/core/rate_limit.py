"""Fixed-window rate limiting for users, global traffic, and providers."""

from __future__ import annotations

import time
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.cache import CacheManager
from app.core.exceptions import RateLimitExceededError
from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass(slots=True)
class RateLimitResult:
    """Outcome of a rate-limit check."""

    allowed: bool
    remaining: int
    limit: int
    reset_seconds: int


class RateLimiter:
    """Use atomic counters in the selected backend."""

    def __init__(
        self,
        redis_client: Redis | None,
        *,
        key_prefix: str = "subbot:rl",
        local_cache: CacheManager | None = None,
    ) -> None:
        if (redis_client is None) == (local_cache is None):
            raise ValueError("Configure exactly one rate limit backend")
        self.redis = redis_client
        self.local_cache = local_cache
        self.key_prefix = key_prefix

    async def check_limit(
        self,
        *,
        scope: str,
        identifier: str,
        limit: int,
        window_seconds: int,
    ) -> RateLimitResult:
        """Check and consume 1 request token in the current time window."""
        if limit <= 0:
            return RateLimitResult(allowed=True, remaining=0, limit=0, reset_seconds=0)

        now = int(time.time())
        bucket = now // window_seconds
        reset_seconds = max(1, window_seconds - (now % window_seconds))
        key = f"{self.key_prefix}:{scope}:{identifier}:{bucket}"

        try:
            if self.redis is not None:
                async with self.redis.pipeline(transaction=True) as pipe:
                    pipe.incr(key)
                    pipe.expire(key, window_seconds + 2)
                    count, _ = await pipe.execute()
            else:
                assert self.local_cache is not None
                count = await self.local_cache.increment_counter(
                    "rate_limit", key, ttl_seconds=window_seconds + 2
                )
            current = int(count)
            allowed = current <= limit
            remaining = max(0, limit - current)
            return RateLimitResult(
                allowed=allowed,
                remaining=remaining,
                limit=limit,
                reset_seconds=reset_seconds,
            )
        except RedisError as exc:
            # Fail open on transient Redis error to keep bot responsive, but log clearly
            logger.warning("Rate limiter Redis error for %s: %s", key, exc)
            return RateLimitResult(
                allowed=True, remaining=limit, limit=limit, reset_seconds=window_seconds
            )

    async def enforce_user_search(self, user_id: int, limit_per_minute: int) -> None:
        """Enforce per-user search rate limit."""
        result = await self.check_limit(
            scope="user_search",
            identifier=str(user_id),
            limit=limit_per_minute,
            window_seconds=60,
        )
        if not result.allowed:
            raise RateLimitExceededError(
                f"User {user_id} exceeded search limit ({limit_per_minute}/min)",
                retry_after=float(result.reset_seconds),
            )

    async def enforce_user_download(self, user_id: int, limit_per_minute: int) -> None:
        """Enforce per-user download rate limit."""
        result = await self.check_limit(
            scope="user_download",
            identifier=str(user_id),
            limit=limit_per_minute,
            window_seconds=60,
        )
        if not result.allowed:
            raise RateLimitExceededError(
                f"User {user_id} exceeded download limit ({limit_per_minute}/min)",
                retry_after=float(result.reset_seconds),
            )

    async def enforce_global_limit(self, limit_per_second: int) -> None:
        """Enforce global bot request rate limit."""
        result = await self.check_limit(
            scope="global",
            identifier="all",
            limit=limit_per_second,
            window_seconds=1,
        )
        if not result.allowed:
            raise RateLimitExceededError(
                f"Global rate limit exceeded ({limit_per_second}/s)",
                retry_after=float(result.reset_seconds),
            )

    async def check_provider_limit(
        self, provider_name: str, limit_per_minute: int
    ) -> RateLimitResult:
        """Check local provider protection rate limit."""
        return await self.check_limit(
            scope="provider",
            identifier=provider_name,
            limit=limit_per_minute,
            window_seconds=60,
        )

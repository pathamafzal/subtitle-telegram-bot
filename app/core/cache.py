"""Redis caching layer, distributed locks, and quota counters."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger

logger = get_logger(__name__)


class CacheManager:
    """Async Redis wrapper for structured JSON caching, locks, and quota tracking."""

    def __init__(self, redis_client: Redis, *, key_prefix: str = "subbot") -> None:
        self.redis = redis_client
        self.key_prefix = key_prefix

    def _key(self, namespace: str, key: str) -> str:
        return f"{self.key_prefix}:{namespace}:{key}"

    async def get_json(self, namespace: str, key: str) -> Any | None:
        """Get JSON-serialized value from Redis; returns None on miss or Redis failure."""
        full_key = self._key(namespace, key)
        try:
            raw = await self.redis.get(full_key)
            if raw is None:
                await self._record_stat("cache_miss")
                return None
            await self._record_stat("cache_hit")
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            return json.loads(raw)
        except (RedisError, json.JSONDecodeError) as exc:
            logger.warning("Cache read error for %s: %s", full_key, exc)
            return None

    async def set_json(self, namespace: str, key: str, value: Any, *, ttl_seconds: int) -> bool:
        """Store JSON-serialized value in Redis with TTL."""
        full_key = self._key(namespace, key)
        try:
            serialized = json.dumps(value, default=str, ensure_ascii=False)
            await self.redis.set(full_key, serialized, ex=max(1, ttl_seconds))
            return True
        except (RedisError, TypeError) as exc:
            logger.warning("Cache write error for %s: %s", full_key, exc)
            return False

    async def delete(self, namespace: str, key: str) -> bool:
        """Delete a single cache entry."""
        full_key = self._key(namespace, key)
        try:
            deleted = await self.redis.delete(full_key)
            return bool(deleted)
        except RedisError as exc:
            logger.warning("Cache delete error for %s: %s", full_key, exc)
            return False

    async def invalidate_namespace(self, namespace: str, pattern: str = "*") -> int:
        """Invalidate all keys matching namespace and pattern using SCAN."""
        full_pattern = self._key(namespace, pattern)
        removed = 0
        try:
            batch: list[Any] = []
            async for k in self.redis.scan_iter(match=full_pattern, count=100):
                batch.append(k)
                if len(batch) >= 100:
                    removed += int(await self.redis.delete(*batch))
                    batch.clear()
            if batch:
                removed += int(await self.redis.delete(*batch))
        except RedisError as exc:
            logger.warning("Cache invalidation failed for %s: %s", full_pattern, exc)
        return removed

    async def get_bytes(self, namespace: str, key: str) -> bytes | None:
        """Retrieve raw bytes from Redis (used for permitted cached subtitle files)."""
        full_key = self._key(namespace, key)
        try:
            raw = await self.redis.get(full_key)
            if raw is None:
                return None
            return raw if isinstance(raw, bytes) else raw.encode("utf-8")
        except RedisError as exc:
            logger.warning("Cache bytes read error for %s: %s", full_key, exc)
            return None

    async def set_bytes(self, namespace: str, key: str, data: bytes, *, ttl_seconds: int) -> bool:
        """Store raw bytes in Redis with TTL."""
        full_key = self._key(namespace, key)
        try:
            await self.redis.set(full_key, data, ex=max(1, ttl_seconds))
            return True
        except RedisError as exc:
            logger.warning("Cache bytes write error for %s: %s", full_key, exc)
            return False

    async def increment_counter(
        self, namespace: str, key: str, *, amount: int = 1, ttl_seconds: int = 86400
    ) -> int:
        """Atomically increment a counter and ensure TTL is set on creation."""
        full_key = self._key(namespace, key)
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.incrby(full_key, amount)
                pipe.ttl(full_key)
                value, current_ttl = await pipe.execute()
            if current_ttl is None or int(current_ttl) < 0:
                await self.redis.expire(full_key, ttl_seconds)
            return int(value)
        except RedisError as exc:
            logger.warning("Counter increment failed for %s: %s", full_key, exc)
            return 0

    async def get_counter(self, namespace: str, key: str) -> int:
        """Read an integer counter value."""
        full_key = self._key(namespace, key)
        try:
            raw = await self.redis.get(full_key)
            return int(raw) if raw is not None else 0
        except (RedisError, ValueError):
            return 0

    @asynccontextmanager
    async def distributed_lock(self, name: str, *, ttl_seconds: int = 30) -> AsyncIterator[bool]:
        """Acquire a best-effort Redis distributed lock using SET NX EX."""
        lock_key = self._key("lock", name)
        token = uuid.uuid4().hex
        acquired = False
        try:
            acquired = bool(await self.redis.set(lock_key, token, nx=True, ex=ttl_seconds))
            yield acquired
        except RedisError as exc:
            logger.warning("Distributed lock error for %s: %s", lock_key, exc)
            yield False
        finally:
            if acquired:
                try:
                    current = await self.redis.get(lock_key)
                    if current is not None:
                        decoded = current.decode("utf-8") if isinstance(current, bytes) else current
                        if decoded == token:
                            await self.redis.delete(lock_key)
                except RedisError:
                    pass

    async def ping(self) -> bool:
        """Check Redis connectivity."""
        try:
            return bool(await self.redis.ping())
        except RedisError:
            return False

    async def _record_stat(self, metric: str) -> None:
        with suppress(RedisError):
            await self.redis.incr(self._key("metrics", metric))

    async def get_cache_metrics(self) -> dict[str, int]:
        """Return cache hit/miss totals."""
        hits = await self.get_counter("metrics", "cache_hit")
        misses = await self.get_counter("metrics", "cache_miss")
        return {"hits": hits, "misses": misses}

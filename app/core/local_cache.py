"""Persistent file cache for a single bot on shared hosting."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, TypeVar

from diskcache import Cache, Timeout

from app.core.cache import CacheManager
from app.core.logging import get_logger

logger = get_logger(__name__)
T = TypeVar("T")


class LocalCacheManager(CacheManager):
    """Keep sessions, shared links, and rate limits in SQLite on cPanel."""

    def __init__(self, path: Path) -> None:
        self.key_prefix = "subbot"
        self._cache = Cache(str(path), timeout=1, size_limit=64 * 1024 * 1024)
        self._cache.close()

    async def _call(self, operation: Callable[[Cache], T], *, default: T) -> T:
        def execute() -> T:
            with self._cache as cache:
                return operation(cache)

        try:
            return await asyncio.to_thread(execute)
        except (sqlite3.Error, Timeout, OSError) as exc:
            logger.warning("Local cache operation failed: %s", exc)
            return default

    async def get_json(self, namespace: str, key: str) -> Any | None:
        raw = await self.get_bytes(namespace, key)
        await self._record_stat("cache_miss" if raw is None else "cache_hit")
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    async def set_json(self, namespace: str, key: str, value: Any, *, ttl_seconds: int) -> bool:
        data = json.dumps(value, default=str, ensure_ascii=False).encode()
        return await self.set_bytes(namespace, key, data, ttl_seconds=ttl_seconds)

    async def get_bytes(self, namespace: str, key: str) -> bytes | None:
        full_key = self._key(namespace, key)
        return await self._call(lambda cache: cache.get(full_key), default=None)

    async def set_bytes(self, namespace: str, key: str, data: bytes, *, ttl_seconds: int) -> bool:
        full_key = self._key(namespace, key)
        return await self._call(
            lambda cache: cache.set(full_key, data, expire=max(1, ttl_seconds)), default=False
        )

    async def delete(self, namespace: str, key: str) -> bool:
        full_key = self._key(namespace, key)
        return await self._call(lambda cache: cache.delete(full_key), default=False)

    async def invalidate_namespace(self, namespace: str, pattern: str = "*") -> int:
        full_pattern = self._key(namespace, pattern)

        def remove(cache: Cache) -> int:
            return sum(
                cache.delete(key) for key in cache.iterkeys() if fnmatchcase(key, full_pattern)
            )

        return await self._call(remove, default=0)

    async def increment_counter(
        self, namespace: str, key: str, *, amount: int = 1, ttl_seconds: int = 86400
    ) -> int:
        full_key = self._key(namespace, key)

        def increment(cache: Cache) -> int:
            with cache.transact():
                if cache.add(full_key, amount, expire=max(1, ttl_seconds)):
                    return amount
                return cache.incr(full_key, delta=amount)

        return await self._call(increment, default=0)

    async def get_counter(self, namespace: str, key: str) -> int:
        full_key = self._key(namespace, key)
        return await self._call(lambda cache: int(cache.get(full_key, 0)), default=0)

    @asynccontextmanager
    async def distributed_lock(self, name: str, *, ttl_seconds: int = 30) -> AsyncIterator[bool]:
        key = self._key("lock", name)
        token = uuid.uuid4().hex
        acquired = await self._call(
            lambda cache: cache.add(key, token, expire=ttl_seconds), default=False
        )
        try:
            yield acquired
        finally:
            if acquired:

                def release(cache: Cache) -> None:
                    with cache.transact():
                        if cache.get(key) == token:
                            cache.delete(key)

                await self._call(release, default=None)

    async def ping(self) -> bool:
        def check(cache: Cache) -> bool:
            cache.get(self._key("health", "bot_heartbeat"))
            return True

        return await self._call(check, default=False)

    async def _record_stat(self, metric: str) -> None:
        key = self._key("metrics", metric)
        await self._call(lambda cache: cache.incr(key), default=0)

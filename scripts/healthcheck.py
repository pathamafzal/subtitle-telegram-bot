"""Container healthcheck script for bot, worker, PostgreSQL, and Redis."""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.core.cache import CacheManager
from app.core.config import get_settings
from app.core.local_cache import LocalCacheManager
from app.database.session import DatabaseManager
from redis.asyncio import Redis


async def check_health(target: str) -> int:
    settings = get_settings()
    db = DatabaseManager(settings)
    redis = (
        None if settings.cpanel_mode else Redis.from_url(settings.redis_url, decode_responses=False)
    )
    cache = (
        LocalCacheManager(settings.cpanel_data_dir / "cache")
        if redis is None
        else CacheManager(redis)
    )
    try:
        db_ok = await db.ping()
        cache_ok = await cache.ping()
        if not db_ok or not cache_ok:
            print(f"Healthcheck failed: database={db_ok} cache={cache_ok}", file=sys.stderr)
            return 1

        if target == "bot":
            hb = await cache.get_json("health", "bot_heartbeat")
            if hb is None:
                print("Bot heartbeat is missing", file=sys.stderr)
                return 1
        elif target == "worker":
            hb = await cache.get_json("health", "worker_heartbeat")
            # Worker heartbeat is populated by startup/cron; ping confirms Redis & DB readiness
            if hb is None:
                print("Worker Redis/DB OK (heartbeat pending first cron tick)")
        return 0
    finally:
        if redis is not None:
            await redis.aclose()
        await db.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Subtitle bot healthcheck")
    parser.add_argument("--target", choices=["bot", "worker", "infra"], default="infra")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(check_health(args.target)))


if __name__ == "__main__":
    main()

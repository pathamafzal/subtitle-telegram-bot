"""Container healthcheck script for bot, worker, PostgreSQL, and Redis."""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.core.cache import CacheManager
from app.core.config import get_settings
from app.database.session import DatabaseManager
from redis.asyncio import Redis


async def check_health(target: str) -> int:
    settings = get_settings()
    db = DatabaseManager(settings)
    redis = Redis.from_url(settings.redis_url, decode_responses=False)
    cache = CacheManager(redis)
    try:
        db_ok = await db.ping()
        redis_ok = await cache.ping()
        if not db_ok or not redis_ok:
            print(f"Healthcheck failed: postgres={db_ok} redis={redis_ok}", file=sys.stderr)
            return 1

        if target == "bot":
            hb = await cache.get_json("health", "bot_heartbeat")
            if hb is None:
                print("Bot heartbeat missing in Redis", file=sys.stderr)
                return 1
        elif target == "worker":
            hb = await cache.get_json("health", "worker_heartbeat")
            # Worker heartbeat is populated by startup/cron; ping confirms Redis & DB readiness
            if hb is None:
                print("Worker Redis/DB OK (heartbeat pending first cron tick)")
        return 0
    finally:
        await redis.aclose()
        await db.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Subtitle bot healthcheck")
    parser.add_argument("--target", choices=["bot", "worker", "infra"], default="infra")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(check_health(args.target)))


if __name__ == "__main__":
    main()

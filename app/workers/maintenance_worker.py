"""Periodic maintenance tasks: temp cleanup, provider health, and stats aggregation."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from app.core.logging import get_logger
from app.database.repositories.download_repository import DownloadRepository
from app.database.repositories.provider_repository import ProviderRepository
from app.database.repositories.search_repository import SearchRepository
from app.database.repositories.user_repository import UserRepository

logger = get_logger(__name__)


async def cleanup_temp_files(ctx: dict[str, Any], *, max_age_seconds: int = 1800) -> int:
    """Remove stale temporary subtitle files older than max_age_seconds."""
    settings = ctx["settings"]
    temp_dir = settings.temp_dir
    if not temp_dir.exists():
        return 0

    cutoff = time.time() - max_age_seconds
    removed = 0
    for path in temp_dir.iterdir():
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError as exc:
            logger.warning("Failed to delete stale temp file %s: %s", path, exc)
    if removed:
        logger.info("Cleaned up %d stale temporary subtitle file(s)", removed)
    return removed


async def refresh_provider_health(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Probe providers and cache health snapshot in Redis and PostgreSQL."""
    registry = ctx["registry"]
    cache = ctx["cache"]
    db = ctx["db"]
    settings = ctx["settings"]

    statuses = await registry.check_all_health()
    async with db.session() as session:
        repo = ProviderRepository(session)
        for st in statuses:
            status_str = (
                "healthy" if st.healthy else ("disabled" if not st.enabled else st.circuit_state)
            )
            await repo.update_health(
                st.provider,
                health_status=status_str,
                last_error=st.last_error,
            )

    serialized = [s.model_dump(mode="json") for s in statuses]
    await cache.set_json(
        "health",
        "providers",
        serialized,
        ttl_seconds=settings.cache_ttl_provider_health_seconds,
    )
    await cache.set_json(
        "health",
        "worker_heartbeat",
        {"ts": datetime.now(UTC).isoformat()},
        ttl_seconds=120,
    )
    return serialized


async def aggregate_daily_stats(ctx: dict[str, Any]) -> dict[str, int]:
    """Compute and cache daily operational statistics snapshot."""
    db = ctx["db"]
    cache = ctx["cache"]
    async with db.session() as session:
        total_users = await UserRepository(session).count_total_users()
        active_7d = await UserRepository(session).count_active_users(days=7)
        total_searches = await SearchRepository(session).count_searches()
        total_downloads = await DownloadRepository(session).count_downloads()

    snapshot = {
        "total_users": total_users,
        "active_users_7d": active_7d,
        "total_searches": total_searches,
        "total_downloads": total_downloads,
    }
    await cache.set_json("stats", "daily_summary", snapshot, ttl_seconds=3600)
    logger.info("Aggregated daily stats: %s", snapshot)
    return snapshot

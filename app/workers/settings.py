"""ARQ worker entrypoint and lifecycle configuration."""

from __future__ import annotations

from typing import Any

from arq import cron
from arq.connections import RedisSettings
from redis.asyncio import Redis

from app.core.cache import CacheManager
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.database.session import DatabaseManager
from app.providers.opensubtitles import OpenSubtitlesProvider
from app.providers.registry import ProviderRegistry
from app.providers.subdl import SubDLProvider
from app.services.aggregation_service import SubtitleAggregationService
from app.services.deduplication_service import DeduplicationService
from app.services.download_service import DownloadService
from app.services.ranking_service import RankingService
from app.workers.download_worker import run_background_download
from app.workers.maintenance_worker import (
    aggregate_daily_stats,
    cleanup_temp_files,
    refresh_provider_health,
)
from app.workers.search_worker import run_background_search

logger = get_logger(__name__)


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(
        level=settings.log_level,
        json_format=settings.log_json,
        secrets=settings.secret_values(),
    )
    db = DatabaseManager(settings)
    redis = Redis.from_url(settings.redis_url, decode_responses=False)
    cache = CacheManager(redis)
    registry = ProviderRegistry(
        [
            OpenSubtitlesProvider(settings),
            SubDLProvider(settings),
        ]
    )
    ranking_service = RankingService(settings)
    dedup_service = DeduplicationService()
    aggregation_service = SubtitleAggregationService(
        settings,
        registry,
        ranking_service,
        dedup_service,
        cache=cache,
        db=db,
    )
    download_service = DownloadService(settings, registry, cache=cache, db=db)

    ctx["settings"] = settings
    ctx["db"] = db
    ctx["redis"] = redis
    ctx["cache"] = cache
    ctx["registry"] = registry
    ctx["aggregation_service"] = aggregation_service
    ctx["download_service"] = download_service
    try:
        await refresh_provider_health(ctx)
    except Exception as exc:
        logger.warning("Initial worker health refresh failed: %s", exc)
    logger.info("ARQ worker started")


async def shutdown(ctx: dict[str, Any]) -> None:
    registry: ProviderRegistry | None = ctx.get("registry")
    db: DatabaseManager | None = ctx.get("db")
    redis: Redis | None = ctx.get("redis")
    if registry:
        await registry.close_all()
    if redis:
        await redis.aclose()
    if db:
        await db.dispose()
    logger.info("ARQ worker shut down cleanly")


class WorkerSettings:
    """ARQ WorkerSettings loaded via `arq app.workers.settings.WorkerSettings`."""

    _settings = get_settings()
    redis_settings = RedisSettings.from_dsn(_settings.redis_url)
    max_jobs = _settings.arq_max_jobs
    job_timeout = _settings.arq_job_timeout_seconds
    max_tries = 3

    on_startup = startup
    on_shutdown = shutdown

    functions = [
        run_background_search,
        run_background_download,
        cleanup_temp_files,
        refresh_provider_health,
        aggregate_daily_stats,
    ]

    cron_jobs = [
        cron(cleanup_temp_files, minute={0, 30}),
        cron(refresh_provider_health, minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55}),
        cron(aggregate_daily_stats, minute=15),
    ]

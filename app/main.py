"""Application composition root and Telegram bot runner."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.fsm.storage.base import BaseStorage
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import BotCommand
from arq import create_pool
from arq.connections import RedisSettings
from redis.asyncio import Redis

from app.bot.handlers import create_root_router
from app.bot.middlewares.context import (
    LoggingAndRateLimitMiddleware,
    ServiceContainer,
    ServiceMiddleware,
)
from app.core.cache import CacheManager
from app.core.config import Settings, get_settings
from app.core.exceptions import ConfigurationError
from app.core.local_cache import LocalCacheManager
from app.core.logging import configure_logging, get_logger
from app.core.rate_limit import RateLimiter
from app.database.session import DatabaseManager
from app.providers.opensubtitles import OpenSubtitlesProvider
from app.providers.registry import ProviderRegistry
from app.providers.subdl import SubDLProvider
from app.services.admin_service import AdminService
from app.services.aggregation_service import SubtitleAggregationService
from app.services.delivery_service import DeliveryService
from app.services.download_service import DownloadService
from app.services.media_service import MediaIdentificationService
from app.services.ranking_service import RankingService
from app.services.search_service import SearchService
from app.services.user_service import UserService

logger = get_logger(__name__)


def build_container(
    settings: Settings,
    *,
    db: DatabaseManager,
    redis_client: Redis | None = None,
    registry: ProviderRegistry | None = None,
    arq_pool: object | None = None,
) -> ServiceContainer:
    """Assemble services and infrastructure dependencies via explicit injection."""
    if settings.cpanel_mode:
        cache: CacheManager = LocalCacheManager(settings.cpanel_data_dir / "cache")
        rate_limiter = RateLimiter(None, local_cache=cache)
    else:
        if redis_client is None:
            raise ConfigurationError("Redis is required outside CPANEL_MODE")
        cache = CacheManager(redis_client)
        rate_limiter = RateLimiter(redis_client)
    prov_registry = registry or ProviderRegistry(
        [
            OpenSubtitlesProvider(settings),
            SubDLProvider(settings),
        ]
    )
    subdl = prov_registry.get("subdl")
    media_service = MediaIdentificationService(
        settings, cache=cache, subdl=subdl if isinstance(subdl, SubDLProvider) else None
    )
    ranking_service = RankingService(settings)
    from app.services.deduplication_service import DeduplicationService

    dedup_service = DeduplicationService()
    aggregation_service = SubtitleAggregationService(
        settings,
        prov_registry,
        ranking_service,
        dedup_service,
        cache=cache,
        db=db,
    )
    search_service = SearchService(
        settings,
        media_service,
        aggregation_service,
        cache=cache,
        db=db,
    )
    download_service = DownloadService(settings, prov_registry, cache=cache, db=db)
    delivery_service = DeliveryService(db=db)
    user_service = UserService(db)
    admin_service = AdminService(settings, db, prov_registry, cache=cache)

    return ServiceContainer(
        settings=settings,
        db=db,
        cache=cache,
        rate_limiter=rate_limiter,
        registry=prov_registry,
        media_service=media_service,
        ranking_service=ranking_service,
        aggregation_service=aggregation_service,
        search_service=search_service,
        download_service=download_service,
        delivery_service=delivery_service,
        user_service=user_service,
        admin_service=admin_service,
        arq_pool=arq_pool,
    )


def create_dispatcher(
    container: ServiceContainer, *, storage: BaseStorage | None = None
) -> Dispatcher:
    """Create configured aiogram Dispatcher with middlewares and routers."""
    fsm_storage = storage or MemoryStorage()
    dp = Dispatcher(storage=fsm_storage)
    rate_mw = LoggingAndRateLimitMiddleware(container.settings, container.rate_limiter)
    svc_mw = ServiceMiddleware(container)

    dp["container"] = container
    for observer in (dp.message, dp.callback_query, dp.inline_query):
        observer.outer_middleware(svc_mw)
        observer.outer_middleware(rate_mw)
    dp.include_router(create_root_router())
    return dp


async def _heartbeat_loop(cache: CacheManager, stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        await cache.set_json(
            "health",
            "bot_heartbeat",
            {"ts": datetime.now(UTC).isoformat()},
            ttl_seconds=90,
        )
        with suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=30.0)


async def _register_bot_commands(bot: Bot) -> None:
    commands = [
        BotCommand(command="start", description="Start and view instructions"),
        BotCommand(command="search", description="Search movie or series subtitles"),
        BotCommand(command="language", description="Select Persian / English preference"),
        BotCommand(command="ui_language", description="Change the bot interface language"),
        BotCommand(command="settings", description="View and edit bot settings"),
        BotCommand(command="stats", description="View your search & download stats"),
        BotCommand(command="help", description="Show help and examples"),
        BotCommand(command="cancel", description="Cancel active prompt"),
    ]
    await bot.set_my_commands(commands)


async def run_bot() -> None:
    """Start the Telegram bot polling loop with graceful resource cleanup."""
    settings = get_settings()
    configure_logging(
        level=settings.log_level,
        json_format=settings.log_json,
        secrets=settings.secret_values(),
    )

    bot_token = settings.bot_token.get_secret_value().strip()
    if not bot_token or "REPLACE_WITH" in bot_token:
        raise ConfigurationError("BOT_TOKEN must be configured before starting the bot")

    db = DatabaseManager(settings)
    redis = (
        None if settings.cpanel_mode else Redis.from_url(settings.redis_url, decode_responses=False)
    )
    arq_pool = None
    if redis is not None and settings.enable_background_workers:
        try:
            arq_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
        except Exception as exc:
            logger.warning("Could not connect ARQ pool (continuing inline): %s", exc)

    container = build_container(settings, db=db, redis_client=redis, arq_pool=arq_pool)

    # Verify the selected storage backends at startup.
    db_ok = await db.ping()
    cache_ok = await container.cache.ping()
    if not db_ok:
        logger.error("Database ping failed on startup")
    if not cache_ok:
        logger.error("Cache ping failed on startup")
    if settings.cpanel_mode and not (db_ok and cache_ok):
        await db.dispose()
        raise ConfigurationError("Local database or cache is not available")

    with suppress(Exception):
        await container.admin_service.sync_providers_to_db()

    storage: BaseStorage = RedisStorage(redis=redis) if redis and cache_ok else MemoryStorage()
    dp = create_dispatcher(container, storage=storage)
    proxy_url = settings.telegram_proxy_url.get_secret_value().strip() or None
    bot = Bot(
        token=bot_token,
        session=AiohttpSession(proxy=proxy_url),
        default=DefaultBotProperties(parse_mode=ParseMode(settings.bot_parse_mode)),
    )

    stop_event = asyncio.Event()
    hb_task = asyncio.create_task(_heartbeat_loop(container.cache, stop_event))

    try:
        with suppress(Exception):
            await _register_bot_commands(bot)
        logger.info(
            "Starting subtitle bot (env=%s, active_providers=%s)",
            settings.environment,
            [p.name for p in container.registry.active_providers()],
        )
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        stop_event.set()
        hb_task.cancel()
        with suppress(asyncio.CancelledError):
            await hb_task
        await bot.session.close()
        await container.media_service.close()
        await container.registry.close_all()
        if arq_pool is not None:
            await arq_pool.aclose()
        if redis is not None:
            await redis.aclose()
        await db.dispose()
        logger.info("Subtitle bot shut down cleanly")


def main() -> None:
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()

"""Admin statistics, provider management, health checks, and broadcast service."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter

from app.core.cache import CacheManager
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.security import ensure_admin
from app.database.models import Provider, ProviderUsage, Report
from app.database.repositories.download_repository import DownloadRepository
from app.database.repositories.provider_repository import ProviderRepository
from app.database.repositories.report_repository import ReportRepository
from app.database.repositories.search_repository import SearchRepository
from app.database.repositories.user_repository import UserRepository
from app.database.session import DatabaseManager
from app.providers.registry import ProviderRegistry
from app.schemas.subtitle import ProviderHealthStatus

logger = get_logger(__name__)


@dataclass(slots=True)
class SystemStatsSnapshot:
    total_users: int
    active_users_7d: int
    total_searches: int
    total_downloads: int
    successful_downloads: int
    cache_hits: int
    cache_misses: int


@dataclass(slots=True)
class BroadcastResult:
    total_targets: int
    sent: int
    failed: int
    blocked: int


class AdminService:
    """Authorized admin operations for observability, provider control, and broadcasts."""

    def __init__(
        self,
        settings: Settings,
        db: DatabaseManager,
        registry: ProviderRegistry,
        *,
        cache: CacheManager | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.registry = registry
        self.cache = cache

    def assert_admin(self, telegram_user_id: int | None) -> None:
        ensure_admin(telegram_user_id, self.settings.admin_ids)

    async def sync_providers_to_db(self) -> None:
        """Ensure registered providers exist in DB and reflect persisted enabled state."""
        async with self.db.session() as session:
            repo = ProviderRepository(session)
            for idx, prov in enumerate(self.registry.all_providers()):
                db_prov = await repo.get_by_name(prov.name)
                if db_prov is None:
                    db_prov = await repo.get_or_create(prov.name, priority=(idx + 1) * 10)
                    db_prov.enabled = prov.enabled
                else:
                    prov.enabled = db_prov.enabled

    async def get_system_stats(self, admin_user_id: int) -> SystemStatsSnapshot:
        self.assert_admin(admin_user_id)
        async with self.db.session() as session:
            user_repo = UserRepository(session)
            search_repo = SearchRepository(session)
            dl_repo = DownloadRepository(session)
            total_users = await user_repo.count_total_users()
            active_7d = await user_repo.count_active_users(days=7)
            total_searches = await search_repo.count_searches()
            total_downloads = await dl_repo.count_downloads()
            success_downloads = await dl_repo.count_downloads(status="completed")

        cache_metrics = (
            await self.cache.get_cache_metrics() if self.cache else {"hits": 0, "misses": 0}
        )
        return SystemStatsSnapshot(
            total_users=total_users,
            active_users_7d=active_7d,
            total_searches=total_searches,
            total_downloads=total_downloads,
            successful_downloads=success_downloads,
            cache_hits=cache_metrics["hits"],
            cache_misses=cache_metrics["misses"],
        )

    async def get_provider_statuses(
        self, admin_user_id: int
    ) -> tuple[list[ProviderHealthStatus], list[tuple[Provider, ProviderUsage]]]:
        self.assert_admin(admin_user_id)
        health = await self.registry.check_all_health()
        async with self.db.session() as session:
            repo = ProviderRepository(session)
            usage = await repo.get_usage_for_date(datetime.now(UTC).date())
        return health, usage

    async def toggle_provider(
        self, admin_user_id: int, provider_name: str, *, enabled: bool
    ) -> bool:
        self.assert_admin(admin_user_id)
        updated = self.registry.set_enabled(provider_name, enabled)
        if not updated:
            return False
        async with self.db.session() as session:
            repo = ProviderRepository(session)
            await repo.get_or_create(provider_name)
            await repo.set_enabled(provider_name, enabled)
        return True

    async def get_recent_errors(self, admin_user_id: int, *, limit: int = 10) -> list[Report]:
        self.assert_admin(admin_user_id)
        async with self.db.session() as session:
            repo = ReportRepository(session)
            return await repo.get_recent_reports(limit=limit)

    async def check_infrastructure_health(self, admin_user_id: int) -> dict[str, bool]:
        self.assert_admin(admin_user_id)
        db_ok = await self.db.ping()
        redis_ok = await self.cache.ping() if self.cache else False
        return {"postgres": db_ok, "redis": redis_ok, "bot": True}

    async def broadcast_message(
        self,
        admin_user_id: int,
        *,
        bot: Bot,
        text: str,
    ) -> BroadcastResult:
        """Broadcast an announcement to non-blocked users respecting Telegram rate limits."""
        self.assert_admin(admin_user_id)
        async with self.db.session() as session:
            user_repo = UserRepository(session)
            user_ids = await user_repo.list_all_telegram_ids(exclude_blocked=True)

        sent = 0
        failed = 0
        blocked = 0
        blocked_ids: list[int] = []

        for uid in user_ids:
            try:
                await bot.send_message(chat_id=uid, text=text)
                sent += 1
            except TelegramForbiddenError:
                blocked += 1
                blocked_ids.append(uid)
            except TelegramRetryAfter as exc:
                await asyncio.sleep(min(exc.retry_after, 10))
                try:
                    await bot.send_message(chat_id=uid, text=text)
                    sent += 1
                except Exception:
                    failed += 1
            except Exception as exc:
                logger.warning("Broadcast send failed for user %s: %s", uid, exc)
                failed += 1
            # Stay comfortably under Telegram's ~30 msg/s broadcast limit
            await asyncio.sleep(0.05)

        if blocked_ids:
            async with self.db.session() as session:
                user_repo = UserRepository(session)
                for uid in blocked_ids:
                    u = await user_repo.get_by_telegram_id(uid)
                    if u is not None:
                        u.is_blocked = True

        return BroadcastResult(
            total_targets=len(user_ids),
            sent=sent,
            failed=failed,
            blocked=blocked,
        )

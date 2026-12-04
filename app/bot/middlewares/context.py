"""Dependency injection, correlation logging, and rate-limiting middlewares."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, InlineQuery, Message, TelegramObject

from app.bot.localization import interface_language, user_error
from app.core.cache import CacheManager
from app.core.config import Settings
from app.core.exceptions import RateLimitExceededError
from app.core.logging import correlation_id_var, get_logger, user_id_var
from app.core.rate_limit import RateLimiter
from app.database.session import DatabaseManager
from app.providers.registry import ProviderRegistry
from app.services.admin_service import AdminService
from app.services.aggregation_service import SubtitleAggregationService
from app.services.delivery_service import DeliveryService
from app.services.download_service import DownloadService
from app.services.media_service import MediaIdentificationService
from app.services.ranking_service import RankingService
from app.services.search_service import SearchService
from app.services.user_service import UserService

logger = get_logger(__name__)


@dataclass
class ServiceContainer:
    """Dependency injection container passed into bot handlers."""

    settings: Settings
    db: DatabaseManager
    cache: CacheManager
    rate_limiter: RateLimiter
    registry: ProviderRegistry
    media_service: MediaIdentificationService
    ranking_service: RankingService
    aggregation_service: SubtitleAggregationService
    search_service: SearchService
    download_service: DownloadService
    delivery_service: DeliveryService
    user_service: UserService
    admin_service: AdminService
    arq_pool: Any | None = None


class ServiceMiddleware(BaseMiddleware):
    """Injects services and settings into aiogram handler data."""

    def __init__(self, container: ServiceContainer) -> None:
        self.container = container

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        data["container"] = self.container
        data["settings"] = self.container.settings
        user = getattr(event, "from_user", None)
        selected = (
            await self.container.user_service.get_interface_language(user.id) if user else None
        )
        data["selected_interface_language"] = selected
        default = "fa" if user and (user.language_code or "").startswith("fa") else "en"
        token = interface_language.set(selected or default)
        try:
            return await handler(event, data)
        finally:
            interface_language.reset(token)


class LoggingAndRateLimitMiddleware(BaseMiddleware):
    """Sets correlation context and enforces global/user rate limits."""

    def __init__(self, settings: Settings, rate_limiter: RateLimiter) -> None:
        self.settings = settings
        self.rate_limiter = rate_limiter

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        cid = uuid.uuid4().hex[:12]
        user = getattr(event, "from_user", None)
        uid = user.id if user else None

        cid_tok = correlation_id_var.set(cid)
        uid_tok = user_id_var.set(uid)
        try:
            await self.rate_limiter.enforce_global_limit(
                self.settings.rate_limit_global_requests_per_second
            )
            return await handler(event, data)
        except RateLimitExceededError as exc:
            logger.warning("Global rate limit hit: %s", exc.message)
            if isinstance(event, Message):
                await event.answer(user_error(exc))
            elif isinstance(event, CallbackQuery):
                await event.answer(user_error(exc), show_alert=True)
            elif isinstance(event, InlineQuery):
                await event.answer([], cache_time=0, is_personal=True)
            return None
        finally:
            correlation_id_var.reset(cid_tok)
            user_id_var.reset(uid_tok)

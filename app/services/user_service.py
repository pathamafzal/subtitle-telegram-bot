"""User management, preferences, statistics, and isolated download history."""

from __future__ import annotations

from dataclasses import dataclass

from app.database.models import Download, User
from app.database.repositories.download_repository import DownloadRepository
from app.database.repositories.user_repository import UserRepository
from app.database.session import DatabaseManager
from app.utils.language import SUPPORTED_LANGUAGES, normalize_language_list


@dataclass(slots=True)
class UserStatsSummary:
    """User statistics and recent downloads snapshot."""

    telegram_user_id: int
    preferred_languages: list[str]
    search_count: int
    download_count: int
    first_seen_at: str
    last_activity_at: str
    recent_downloads: list[Download]


class UserService:
    """Manages Telegram user records, language settings, and personal stats."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    async def ensure_user(self, telegram_user_id: int, *, username: str | None = None) -> User:
        async with self.db.session() as session:
            repo = UserRepository(session)
            return await repo.get_or_create(telegram_user_id, username=username)

    async def get_preferred_languages(self, telegram_user_id: int) -> list[str]:
        async with self.db.session() as session:
            repo = UserRepository(session)
            user = await repo.get_or_create(telegram_user_id)
            return normalize_language_list(user.preferred_languages)

    async def get_interface_language(self, telegram_user_id: int) -> str | None:
        async with self.db.session() as session:
            user = await UserRepository(session).get_by_telegram_id(telegram_user_id)
            return user.interface_language if user else None

    async def set_interface_language(self, telegram_user_id: int, language: str) -> None:
        async with self.db.session() as session:
            user = await UserRepository(session).get_or_create(telegram_user_id)
            user.interface_language = language

    async def set_preferred_languages(
        self, telegram_user_id: int, languages: list[str]
    ) -> list[str]:
        normalized = normalize_language_list(languages)
        async with self.db.session() as session:
            repo = UserRepository(session)
            await repo.get_or_create(telegram_user_id)
            await repo.update_preferred_languages(telegram_user_id, normalized)
        return normalized

    async def toggle_language(self, telegram_user_id: int, lang: str) -> list[str]:
        """Set language preference ('fa', 'en', or 'both')."""
        target = list(SUPPORTED_LANGUAGES) if lang == "both" else normalize_language_list([lang])
        return await self.set_preferred_languages(telegram_user_id, target)

    async def get_user_stats(self, telegram_user_id: int) -> UserStatsSummary:
        async with self.db.session() as session:
            user_repo = UserRepository(session)
            dl_repo = DownloadRepository(session)
            user = await user_repo.get_or_create(telegram_user_id)
            recent = await dl_repo.get_user_downloads(user.id, limit=5)
            return UserStatsSummary(
                telegram_user_id=user.telegram_user_id,
                preferred_languages=normalize_language_list(user.preferred_languages),
                search_count=user.search_count,
                download_count=user.download_count,
                first_seen_at=user.first_seen_at.strftime("%Y-%m-%d %H:%M UTC"),
                last_activity_at=user.last_activity_at.strftime("%Y-%m-%d %H:%M UTC"),
                recent_downloads=recent,
            )

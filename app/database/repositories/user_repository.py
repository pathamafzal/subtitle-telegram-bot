"""User repository for Telegram user lifecycle and statistics."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.base import utcnow
from app.database.models import User


class UserRepository:
    """Data access methods for User entities."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_telegram_id(self, telegram_user_id: int) -> User | None:
        stmt = select(User).where(User.telegram_user_id == telegram_user_id)
        return await self.session.scalar(stmt)

    async def get_by_id(self, user_id: int) -> User | None:
        stmt = select(User).where(User.id == user_id)
        return await self.session.scalar(stmt)

    async def get_or_create(self, telegram_user_id: int, *, username: str | None = None) -> User:
        user = await self.get_by_telegram_id(telegram_user_id)
        now = utcnow()
        if user is None:
            user = User(
                telegram_user_id=telegram_user_id,
                username=username,
                preferred_languages=["fa", "en"],
                first_seen_at=now,
                last_activity_at=now,
            )
            self.session.add(user)
            await self.session.flush()
            return user

        user.last_activity_at = now
        if username is not None and user.username != username:
            user.username = username
        await self.session.flush()
        return user

    async def update_preferred_languages(
        self, telegram_user_id: int, languages: list[str]
    ) -> User | None:
        user = await self.get_by_telegram_id(telegram_user_id)
        if user is None:
            return None
        user.preferred_languages = languages
        user.last_activity_at = utcnow()
        await self.session.flush()
        return user

    async def increment_search_count(self, user_id: int) -> None:
        user = await self.get_by_id(user_id)
        if user is not None:
            user.search_count += 1
            user.last_activity_at = utcnow()
            await self.session.flush()

    async def increment_download_count(self, user_id: int) -> None:
        user = await self.get_by_id(user_id)
        if user is not None:
            user.download_count += 1
            user.last_activity_at = utcnow()
            await self.session.flush()

    async def count_total_users(self) -> int:
        stmt = select(func.count(User.id))
        return int(await self.session.scalar(stmt) or 0)

    async def count_active_users(self, *, days: int = 7) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        stmt = select(func.count(User.id)).where(User.last_activity_at >= cutoff)
        return int(await self.session.scalar(stmt) or 0)

    async def list_all_telegram_ids(self, *, exclude_blocked: bool = True) -> list[int]:
        stmt = select(User.telegram_user_id)
        if exclude_blocked:
            stmt = stmt.where(User.is_blocked.is_(False))
        result = await self.session.scalars(stmt)
        return list(result.all())

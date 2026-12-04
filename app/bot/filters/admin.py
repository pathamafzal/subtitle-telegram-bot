"""Admin authorization filter."""

from __future__ import annotations

from aiogram.filters import BaseFilter
from aiogram.types import CallbackQuery, Message

from app.core.config import Settings


class AdminFilter(BaseFilter):
    """Allows handler execution only for configured ADMIN_IDS."""

    async def __call__(self, event: Message | CallbackQuery, settings: Settings) -> bool:
        user = event.from_user
        return bool(user and settings.is_admin(user.id))

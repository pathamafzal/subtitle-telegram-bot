"""Global aiogram error boundary."""

from __future__ import annotations

from contextlib import suppress

from aiogram import Router
from aiogram.types import ErrorEvent

from app.bot.localization import interface_language, user_error
from app.bot.middlewares.context import ServiceContainer
from app.core.exceptions import SubtitleBotError
from app.core.logging import get_logger

logger = get_logger(__name__)

router = Router(name="errors")


@router.error()
async def handle_bot_error(event: ErrorEvent, container: ServiceContainer) -> bool:
    """Log unhandled update errors cleanly and notify the user without exposing internals."""
    exc = event.exception
    if isinstance(exc, SubtitleBotError):
        logger.warning("Handled domain error: %s", exc.message)
    else:
        logger.exception("Unhandled error while processing update", exc_info=exc)

    update = event.update
    source = update.callback_query or update.message or update.inline_query
    user = source.from_user if source else None
    locale = "fa" if user and (user.language_code or "").startswith("fa") else "en"
    if user:
        with suppress(Exception):
            locale = await container.user_service.get_interface_language(user.id) or locale
    token = interface_language.set(locale)
    try:
        with suppress(Exception):
            if update.callback_query:
                await update.callback_query.answer(user_error(exc), show_alert=True)
            elif update.message:
                await update.message.answer(user_error(exc))
            elif update.inline_query:
                await update.inline_query.answer([], cache_time=0, is_personal=True)
    finally:
        interface_language.reset(token)
    return True

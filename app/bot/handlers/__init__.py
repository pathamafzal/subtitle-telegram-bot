"""Bot router assembly."""

from aiogram import Router

from app.bot.handlers import admin, callbacks, commands, errors, inline_search, search


def create_root_router() -> Router:
    """Create and wire the root aiogram router in deterministic priority order."""
    root = Router()
    root.include_router(errors.router)
    root.include_router(admin.router)
    root.include_router(commands.router)
    root.include_router(callbacks.router)
    root.include_router(search.router)
    root.include_router(inline_search.router)
    return root

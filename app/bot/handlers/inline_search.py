"""Share title matches in inline mode and open the selected search in private chat."""

from __future__ import annotations

import asyncio
import re
import secrets

from aiogram import Router
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputTextMessageContent,
    Message,
    User,
)
from pydantic import BaseModel

from app.bot.handlers.search import process_search_query
from app.bot.keyboards.inline import media_label
from app.bot.localization import tr
from app.bot.middlewares.context import ServiceContainer
from app.schemas.media import MediaCandidate, ParsedQuery

router = Router(name="inline_search")
_TICKET = re.compile(r"in_[a-f0-9]{24}")


class SharedSearch(BaseModel):
    query: ParsedQuery
    title: MediaCandidate


def is_inline_link(payload: str) -> bool:
    return bool(_TICKET.fullmatch(payload))


async def resume_inline_search(
    message: Message, payload: str, container: ServiceContainer, *, requested_by: User | None = None
) -> None:
    if not is_inline_link(payload):
        return
    cached = await container.cache.get_json("inline_search", payload)
    if cached is None:
        await message.answer(
            tr(
                "This search link has expired. Send the title here to try again.",
                "این لینک جست‌وجو منقضی شده. نام فیلم یا سریال را همین‌جا بفرست.",
            )
        )
        return
    search = SharedSearch.model_validate(cached)
    await process_search_query(
        message,
        search.query.raw_query,
        container,
        resolved=(search.query, search.title),
        requested_by=requested_by,
    )


@router.inline_query()
async def search_inline(
    query: InlineQuery, container: ServiceContainer, selected_interface_language: str | None
) -> None:
    if selected_interface_language is None:
        await query.answer(
            [],
            cache_time=0,
            is_personal=True,
            button=InlineQueryResultsButton(
                text=tr("Choose your language", "انتخاب زبان ربات"),
                start_parameter="inline_setup",
            ),
        )
        return

    text = query.query.strip()
    if not 2 <= len(text) <= 250 or query.bot is None:
        await query.answer([], cache_time=0, is_personal=True)
        return
    rate = await container.rate_limiter.check_limit(
        scope="inline_search",
        identifier=str(query.from_user.id),
        limit=container.settings.rate_limit_inline_queries_per_minute,
        window_seconds=60,
    )
    if not rate.allowed:
        await query.answer([], cache_time=0, is_personal=True)
        return
    try:
        async with asyncio.timeout(5):
            parsed, candidates = await container.search_service.prepare_search(text)
    except TimeoutError:
        await query.answer([], cache_time=0, is_personal=True)
        return

    username = (await query.bot.me()).username
    if not username:
        await query.answer([], cache_time=0, is_personal=True)
        return
    results = []
    for candidate in candidates[:6]:
        token = f"in_{secrets.token_hex(12)}"
        shared = SharedSearch(query=parsed, title=candidate)
        if not await container.cache.set_json(
            "inline_search", token, shared.model_dump(mode="json"), ttl_seconds=86400
        ):
            continue
        label = media_label(candidate, max_length=128)
        has_episode_details = parsed.season is not None or parsed.episode is not None
        episode = parsed.raw_query if has_episode_details else ""
        shared_text = f"{label}\n{episode}" if episode else label
        results.append(
            InlineQueryResultArticle(
                id=token,
                title=label,
                description=tr("Share a link to subtitles", "اشتراک‌گذاری لینک زیرنویس"),
                input_message_content=InputTextMessageContent(
                    message_text=shared_text, parse_mode=None
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=tr("Find subtitles", "پیدا کردن زیرنویس"),
                                url=f"https://t.me/{username}?start={token}",
                            )
                        ]
                    ]
                ),
            )
        )
    await query.answer(results, cache_time=30, is_personal=True)

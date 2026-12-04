"""Core user commands: /start, /help, /search, /language, /stats, /settings, /cancel."""

from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.handlers.inline_search import is_inline_link, resume_inline_search
from app.bot.handlers.search import process_search_query
from app.bot.keyboards.inline import (
    format_language_summary,
    interface_language_keyboard,
    user_language_preference_keyboard,
)
from app.bot.localization import interface_language, subtitle_language, tr
from app.bot.middlewares.context import ServiceContainer
from app.bot.states.search import SearchStates

router = Router(name="commands")

_LANGUAGE_PROMPT = "زبان ربات را انتخاب کن.\nChoose your bot language."


def _welcome_text() -> str:
    return tr(
        "<b>Welcome to Subhub!</b>\n\n"
        "Send a title to find subtitles. For a series, add the season and episode.\n\n"
        "• <code>Interstellar 2014</code>\n"
        "• <code>Breaking Bad S02E03</code>\n\n"
        "Use /language to choose subtitle languages and /help to see all commands.",
        "<b>به ساب‌هاب خوش اومدی!</b>\n\n"
        "اسم فیلم یا سریال رو بفرست تا زیرنویسش رو پیدا کنم. "
        "برای سریال، شمارهٔ فصل و قسمت رو هم بنویس.\n\n"
        "• <code>Interstellar 2014</code>\n"
        "• <code>Breaking Bad S02E03</code>\n\n"
        "با /language زبان زیرنویس رو انتخاب کن و با /help راهنمای ربات رو ببین.",
    )


def _welcome_keyboard(payload: str) -> InlineKeyboardMarkup | None:
    if payload != "inline_setup":
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=tr("Search in another chat", "جست‌وجو در چت دیگر"),
                    switch_inline_query="",
                )
            ]
        ]
    )


@router.message(Command("start"))
async def cmd_start(
    message: Message,
    state: FSMContext,
    command: CommandObject,
    container: ServiceContainer,
    selected_interface_language: str | None,
) -> None:
    await state.clear()
    if message.from_user is None:
        return
    await container.user_service.ensure_user(
        message.from_user.id, username=message.from_user.username
    )
    payload = command.args or ""
    if selected_interface_language is None:
        await message.answer(
            _LANGUAGE_PROMPT,
            reply_markup=interface_language_keyboard(
                message.from_user.id,
                payload if is_inline_link(payload) or payload == "inline_setup" else "",
            ),
        )
    elif is_inline_link(payload):
        await resume_inline_search(message, payload, container)
    else:
        await message.answer(_welcome_text(), reply_markup=_welcome_keyboard(payload))


@router.message(Command("ui_language"))
async def cmd_interface_language(message: Message) -> None:
    if message.from_user is not None:
        await message.answer(
            tr("Choose your bot language.", "زبان ربات رو انتخاب کن."),
            reply_markup=interface_language_keyboard(message.from_user.id),
        )


@router.callback_query(F.data == "ui:menu")
async def cb_interface_menu(callback: CallbackQuery) -> None:
    if isinstance(callback.message, Message):
        await callback.message.answer(
            tr("Choose your bot language.", "زبان ربات رو انتخاب کن."),
            reply_markup=interface_language_keyboard(callback.from_user.id),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("ui:"))
async def cb_interface_language(callback: CallbackQuery, container: ServiceContainer) -> None:
    parts = (callback.data or "").split(":", 3)
    if (
        len(parts) != 4
        or parts[1] not in {"fa", "en"}
        or parts[2] != str(callback.from_user.id)
        or not isinstance(callback.message, Message)
    ):
        await callback.answer(
            tr("This menu is unavailable.", "این منو در دسترس نیست."), show_alert=True
        )
        return
    _, language, _, payload = parts
    await container.user_service.set_interface_language(callback.from_user.id, language)
    token = interface_language.set(language)
    try:
        await callback.answer(tr("Language saved.", "زبان ربات ذخیره شد."))
        await callback.message.edit_text(_welcome_text(), reply_markup=_welcome_keyboard(payload))
        if is_inline_link(payload):
            await resume_inline_search(
                callback.message, payload, container, requested_by=callback.from_user
            )
    finally:
        interface_language.reset(token)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        tr(
            "<b>Help</b>\n\n"
            "/search — Find subtitles by title, episode, or release name\n"
            "/language — Choose subtitle languages\n"
            "/ui_language — Change the bot language\n"
            "/settings — View your preferences\n"
            "/stats — View your search and download history\n"
            "/cancel — Cancel the current prompt\n\n"
            "Send a title here, or type the bot’s @username and a title in another chat.",
            "<b>راهنمای ساب‌هاب</b>\n\n"
            "/search — جست‌وجوی زیرنویس با نام، شمارهٔ قسمت یا نام فایل\n"
            "/language — انتخاب زبان زیرنویس\n"
            "/ui_language — تغییر زبان ربات\n"
            "/settings — تنظیمات\n"
            "/stats — آمار جست‌وجو و دانلود\n"
            "/cancel — لغو درخواست فعلی\n\n"
            "اسم فیلم رو همین‌جا بفرست. در چت دیگه‌ای هم می‌تونی "
            "اول نام کاربری ربات و بعد اسم فیلم رو بنویسی.",
        )
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    current = await state.get_state()
    await state.clear()
    if current:
        await message.answer(
            tr(
                "Cancelled. Send a title whenever you’re ready.",
                "لغو شد. هر وقت خواستی، اسم فیلم یا سریال رو بفرست.",
            )
        )
    else:
        await message.answer(
            tr(
                "There’s nothing to cancel. Send a movie or series title to search.",
                "درخواستی برای لغو نیست. برای جست‌وجو اسم فیلم یا سریال رو بفرست.",
            )
        )


@router.message(Command("search"))
async def cmd_search(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    container: ServiceContainer,
) -> None:
    query = (command.args or "").strip()
    if not query:
        await state.set_state(SearchStates.waiting_for_query)
        await message.answer(
            tr(
                "Send a title like <code>Breaking Bad S02E03</code>, or use /cancel.",
                "اسم فیلم یا سریال رو بفرست، مثلاً <code>Breaking Bad S02E03</code>. "
                "برای لغو /cancel بزن.",
            )
        )
        return
    await state.clear()
    await process_search_query(message, query, container)


@router.message(Command("language"))
async def cmd_language(message: Message, container: ServiceContainer) -> None:
    if message.from_user is None:
        return
    langs = await container.user_service.get_preferred_languages(message.from_user.id)
    summary = html.escape(format_language_summary(langs))
    await message.answer(
        tr(
            f"Current subtitle languages: <b>{summary}</b>\nChoose below to change them.",
            f"زبان زیرنویس فعلی: <b>{summary}</b>\nبرای تغییر، یکی از گزینه‌های زیر رو انتخاب کن.",
        ),
        reply_markup=user_language_preference_keyboard(langs),
    )


@router.message(Command("settings"))
async def cmd_settings(message: Message, container: ServiceContainer) -> None:
    if message.from_user is None:
        return
    langs = await container.user_service.get_preferred_languages(message.from_user.id)
    active_providers = [p.name for p in container.registry.active_providers()]
    prov_text = ", ".join(active_providers) or tr("None configured", "منبعی تنظیم نشده")
    summary = html.escape(format_language_summary(langs))
    await message.answer(
        tr(
            "<b>Settings</b>\n\n"
            f"• Interface: <b>English</b>\n• Subtitles: <b>{summary}</b>\n"
            f"• Active sources: <code>{html.escape(prov_text)}</code>",
            "<b>تنظیمات</b>\n\n"
            f"• زبان ربات: <b>فارسی</b>\n• زبان زیرنویس: <b>{summary}</b>\n"
            f"• منابع فعال: <code>{html.escape(prov_text)}</code>",
        ),
        reply_markup=user_language_preference_keyboard(langs, show_interface=True),
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message, container: ServiceContainer) -> None:
    if message.from_user is None:
        return
    stats = await container.user_service.get_user_stats(message.from_user.id)
    lines = [
        tr("<b>Your Activity</b>\n", "<b>فعالیت‌های تو</b>\n"),
        f"• {tr('Searches', 'جست‌وجوها')}: <b>{stats.search_count}</b>",
        f"• {tr('Downloads', 'دانلودها')}: <b>{stats.download_count}</b>",
        f"• {tr('Subtitle languages', 'زبان زیرنویس')}: "
        f"<b>{html.escape(format_language_summary(stats.preferred_languages))}</b>",
        f"• {tr('First visit', 'اولین مراجعه')}: <code>{html.escape(stats.first_seen_at)}</code>",
        f"• {tr('Last active', 'آخرین فعالیت')}: "
        f"<code>{html.escape(stats.last_activity_at)}</code>",
    ]
    if stats.recent_downloads:
        lines.append(tr("\n<b>Recent Downloads</b>", "\n<b>دانلودهای اخیر</b>"))
        for dl in stats.recent_downloads:
            lang_label = subtitle_language(dl.language)
            lines.append(
                f"• <code>{html.escape(dl.file_name[:45])}</code> "
                f"[{html.escape(lang_label)} / {html.escape(dl.provider_name)}]"
            )
    else:
        lines.append(tr("\n<i>No downloads yet.</i>", "\n<i>هنوز زیرنویسی دانلود نکردی.</i>"))

    await message.answer("\n".join(lines))

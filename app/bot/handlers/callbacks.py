"""Inline keyboard callback handlers for media selection, pagination, downloads, and settings."""

from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message

from app.bot.handlers.search import (
    build_language_prompt_text,
    build_results_page_text_and_markup,
    build_series_picker,
    execute_and_present_search,
    present_selected_media,
    remember_series_picker,
    search_title,
)
from app.bot.keyboards.inline import (
    admin_providers_keyboard,
    format_language_summary,
    language_choice_keyboard,
    user_language_preference_keyboard,
)
from app.bot.localization import download_error, tr, user_error
from app.bot.middlewares.context import ServiceContainer
from app.core.exceptions import (
    CallbackExpiredError,
    DeliveryError,
    RateLimitExceededError,
    SubtitleBotError,
    UnauthorizedAdminError,
)
from app.core.logging import get_logger
from app.schemas.media import MediaType
from app.schemas.subtitle import SubtitleResult

logger = get_logger(__name__)

router = Router(name="callbacks")


async def _safe_edit(message: Message, text: str, reply_markup: object = None) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup)  # type: ignore[arg-type]
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def _find_result(
    results_by_lang: dict[str, list[SubtitleResult]], result_id: str
) -> SubtitleResult | None:
    for items in results_by_lang.values():
        for item in items:
            if item.result_id == result_id:
                return item
    return None


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("med:"))
async def cb_select_media(callback: CallbackQuery, container: ServiceContainer) -> None:
    if (
        callback.data is None
        or callback.message is None
        or not isinstance(callback.message, Message)
    ):
        await callback.answer(
            tr("This button is invalid.", "این دکمه معتبر نیست."), show_alert=True
        )
        return

    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer(tr("Invalid choice.", "این انتخاب معتبر نیست."), show_alert=True)
        return

    _, session_id, idx_str = parts
    idx = int(idx_str)

    try:
        session = await container.search_service.get_session(
            session_id, telegram_user_id=callback.from_user.id
        )
    except CallbackExpiredError as exc:
        await callback.answer(user_error(exc), show_alert=True)
        return

    if idx < 0 or idx >= len(session.candidates):
        await callback.answer(tr("Invalid choice.", "این انتخاب معتبر نیست."), show_alert=True)
        return

    chosen = session.candidates[idx]
    updated = await container.search_service.create_session(
        telegram_user_id=session.telegram_user_id,
        raw_query=session.raw_query,
        parsed=session.parsed_query,
        candidates=[chosen],
    )
    await callback.answer(tr("Title selected.", "عنوان انتخاب شد."))
    title = html.escape(chosen.title)
    await _safe_edit(
        callback.message,
        tr(
            f"Looking up <b>{title}</b>…",
            f"دارم <b>{title}</b> رو بررسی می‌کنم…",
        ),
    )
    await present_selected_media(
        status_message=callback.message,
        session=updated,
        container=container,
        username=callback.from_user.username,
    )


@router.callback_query(F.data.startswith("tv:"))
async def cb_select_episode(callback: CallbackQuery, container: ServiceContainer) -> None:
    invalid = tr("This choice is unavailable.", "این گزینه در دسترس نیست.")
    parts = (callback.data or "").split(":")
    if not isinstance(callback.message, Message) or len(parts) < 3:
        await callback.answer(invalid, show_alert=True)
        return
    _, session_id, action, *args = parts
    if len(args) > 2 or any(not part.isascii() or not part.isdecimal() for part in args):
        await callback.answer(invalid, show_alert=True)
        return
    try:
        session = await container.search_service.get_session(
            session_id, telegram_user_id=callback.from_user.id
        )
    except CallbackExpiredError as exc:
        await callback.answer(user_error(exc), show_alert=True)
        return
    series = session.selected_media
    requested_episode = session.parsed_query.episode
    if (
        series is None
        or series.media_type != MediaType.TV
        or (requested_episode is not None and session.parsed_query.season is not None)
    ):
        await callback.answer(invalid, show_alert=True)
        return

    choices = session.series_episodes
    match action, [int(arg) for arg in args]:
        case "seasons", [page] if choices:
            season = None
        case "season", [season] if season in choices and (
            requested_episode is None or requested_episode in choices[season]
        ):
            episode, page = requested_episode, 0 if requested_episode is None else None
        case "episodes", [season, page] if requested_episode is None and season in choices:
            pass
        case "episode", [season, episode] if requested_episode is None and episode in choices.get(
            season, []
        ):
            page = None
        case "pack", [season] if requested_episode is None and (
            season in choices or season == session.parsed_query.season
        ):
            episode, page = None, None
        case "all", [] if (
            not choices and session.parsed_query.season is None and requested_episode is None
        ):
            season, episode, page = None, None, None
        case _:
            await callback.answer(invalid, show_alert=True)
            return

    if page is not None:
        await callback.answer()
        await remember_series_picker(container, callback.message.chat.id, session, season)
        text, keyboard = build_series_picker(session, season=season, page=page)
        await _safe_edit(callback.message, text, keyboard)
        return

    try:
        await container.rate_limiter.enforce_user_search(
            callback.from_user.id, container.settings.rate_limit_user_search_per_minute
        )
    except RateLimitExceededError as exc:
        await callback.answer(user_error(exc), show_alert=True)
        return

    parsed = session.parsed_query.model_copy(
        update={
            "media_type": MediaType.TV,
            "season": season,
            "episode": episode,
        }
    )
    picked = await container.search_service.create_session(
        telegram_user_id=session.telegram_user_id,
        raw_query=session.raw_query,
        parsed=parsed,
        candidates=[series],
    )
    await remember_series_picker(container, callback.message.chat.id, picked, season)
    await callback.answer()
    title = search_title(picked)
    await _safe_edit(
        callback.message,
        tr(
            f"Searching for subtitles for {title}…",
            f"دارم دنبال زیرنویس {title} می‌گردم…",
        ),
    )
    await execute_and_present_search(
        status_message=callback.message,
        session=picked,
        container=container,
        username=callback.from_user.username,
    )


@router.callback_query(F.data.startswith("lng:"))
async def cb_select_language(callback: CallbackQuery, container: ServiceContainer) -> None:
    if callback.data is None or not isinstance(callback.message, Message):
        await callback.answer(
            tr("This button is invalid.", "این دکمه معتبر نیست."), show_alert=True
        )
        return

    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer(tr("Invalid choice.", "این انتخاب معتبر نیست."), show_alert=True)
        return

    _, session_id, lang = parts
    if lang not in {"fa", "en", "all", "menu"}:
        await callback.answer(tr("Invalid choice.", "این انتخاب معتبر نیست."), show_alert=True)
        return

    try:
        session = await container.search_service.get_session(
            session_id, telegram_user_id=callback.from_user.id
        )
    except CallbackExpiredError as exc:
        await callback.answer(user_error(exc), show_alert=True)
        return

    if lang == "menu":
        fa_count = len(session.results_by_language.get("fa", []))
        en_count = len(session.results_by_language.get("en", []))
        await _safe_edit(
            callback.message,
            build_language_prompt_text(session),
            language_choice_keyboard(session.session_id, counts={"fa": fa_count, "en": en_count}),
        )
        await callback.answer()
        return

    text, markup = build_results_page_text_and_markup(
        session,
        lang=lang,
        page=0,
        per_page=container.settings.results_per_page,
    )
    await _safe_edit(callback.message, text, markup)
    await callback.answer()


@router.callback_query(F.data.startswith("pg:"))
async def cb_paginate(callback: CallbackQuery, container: ServiceContainer) -> None:
    if callback.data is None or not isinstance(callback.message, Message):
        await callback.answer(
            tr("This button is invalid.", "این دکمه معتبر نیست."), show_alert=True
        )
        return

    parts = callback.data.split(":")
    if len(parts) != 4 or not parts[3].isdigit():
        await callback.answer(
            tr("This page is unavailable.", "این صفحه در دسترس نیست."), show_alert=True
        )
        return

    _, session_id, lang, page_str = parts
    if lang not in {"fa", "en", "all"}:
        await callback.answer(tr("Invalid choice.", "این انتخاب معتبر نیست."), show_alert=True)
        return

    try:
        session = await container.search_service.get_session(
            session_id, telegram_user_id=callback.from_user.id
        )
    except CallbackExpiredError as exc:
        await callback.answer(user_error(exc), show_alert=True)
        return

    text, markup = build_results_page_text_and_markup(
        session,
        lang=lang,
        page=int(page_str),
        per_page=container.settings.results_per_page,
    )
    await _safe_edit(callback.message, text, markup)
    await callback.answer()


@router.callback_query(F.data.startswith("dl:"))
async def cb_download_subtitle(callback: CallbackQuery, container: ServiceContainer) -> None:
    if callback.data is None or callback.message is None:
        await callback.answer(tr("Invalid download.", "این دانلود معتبر نیست."), show_alert=True)
        return

    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer(tr("Invalid download.", "این دانلود معتبر نیست."), show_alert=True)
        return

    _, session_id, result_id = parts
    try:
        await container.rate_limiter.enforce_user_download(
            callback.from_user.id,
            container.settings.rate_limit_user_download_per_minute,
        )
        session = await container.search_service.get_session(
            session_id, telegram_user_id=callback.from_user.id
        )
    except (CallbackExpiredError, RateLimitExceededError) as exc:
        await callback.answer(user_error(exc), show_alert=True)
        return

    result = _find_result(session.results_by_language, result_id)
    if result is None:
        await callback.answer(
            tr("This result is no longer available.", "این نتیجه دیگه در دسترس نیست."),
            show_alert=True,
        )
        return

    await callback.answer(tr("Getting the subtitle…", "دارم زیرنویس رو می‌گیرم…"))
    bot = callback.bot
    if bot is None:
        return

    try:
        downloaded = await container.download_service.download_and_validate(
            result,
            telegram_user_id=callback.from_user.id,
            username=callback.from_user.username,
            season=session.parsed_query.season,
            episode=session.parsed_query.episode,
        )
        try:
            await container.delivery_service.send_subtitle(
                bot=bot,
                chat_id=callback.message.chat.id,
                result=result,
                downloaded=downloaded,
            )
        except DeliveryError:
            await container.download_service.record_download_outcome(
                telegram_user_id=callback.from_user.id,
                username=callback.from_user.username,
                downloaded=downloaded,
                status="delivery_failed",
            )
            raise
        else:
            await container.download_service.record_download_outcome(
                telegram_user_id=callback.from_user.id,
                username=callback.from_user.username,
                downloaded=downloaded,
                status="completed",
            )
    except SubtitleBotError as exc:
        logger.warning(
            "Download/delivery error for user %s: %s", callback.from_user.id, exc.message
        )
        await callback.message.answer(download_error(exc))
    except Exception:
        logger.exception("Unexpected error during subtitle download/delivery")
        await callback.message.answer(
            tr(
                "I couldn’t send this subtitle. Please try again.",
                "نتونستم این زیرنویس رو بفرستم. دوباره امتحان کن.",
            )
        )


@router.callback_query(F.data.startswith("pref:lang:"))
async def cb_user_language_pref(callback: CallbackQuery, container: ServiceContainer) -> None:
    if callback.data is None or not isinstance(callback.message, Message):
        await callback.answer(
            tr("This button is invalid.", "این دکمه معتبر نیست."), show_alert=True
        )
        return

    lang_choice = callback.data.split(":")[-1]
    if lang_choice not in {"fa", "en", "both"}:
        await callback.answer(tr("Invalid choice.", "این انتخاب معتبر نیست."), show_alert=True)
        return

    updated = await container.user_service.toggle_language(callback.from_user.id, lang_choice)
    summary = format_language_summary(updated)
    await _safe_edit(
        callback.message,
        tr(
            f"Subtitle languages saved: <b>{html.escape(summary)}</b>",
            f"زبان زیرنویس ذخیره شد: <b>{html.escape(summary)}</b>",
        ),
        user_language_preference_keyboard(updated),
    )
    await callback.answer(tr("Saved.", "ذخیره شد."))


@router.callback_query(F.data.startswith("adm:prov:"))
async def cb_admin_toggle_provider(callback: CallbackQuery, container: ServiceContainer) -> None:
    if callback.data is None or not isinstance(callback.message, Message):
        await callback.answer(
            tr("This button is invalid.", "این دکمه معتبر نیست."), show_alert=True
        )
        return

    parts = callback.data.split(":")
    if len(parts) != 4 or parts[3] not in {"on", "off"}:
        await callback.answer(tr("Invalid choice.", "این انتخاب معتبر نیست."), show_alert=True)
        return

    _, _, provider_name, action = parts
    enable = action == "on"
    try:
        ok = await container.admin_service.toggle_provider(
            callback.from_user.id, provider_name, enabled=enable
        )
    except UnauthorizedAdminError as exc:
        await callback.answer(user_error(exc), show_alert=True)
        return

    if not ok:
        await callback.answer(tr("Unknown source.", "منبع ناشناخته است."), show_alert=True)
        return

    statuses, _ = await container.admin_service.get_provider_statuses(callback.from_user.id)
    lines = [tr("<b>Subtitle Sources</b>\n", "<b>منابع زیرنویس</b>\n")]
    for st in statuses:
        state = tr("Enabled", "فعال") if st.enabled else tr("Disabled", "غیرفعال")
        cfg = tr("Configured", "آماده") if st.configured else tr("Missing API key", "بدون کلید API")
        health = tr("Healthy", "سالم") if st.healthy else tr("Unhealthy", "در دسترس نیست")
        lines.append(
            f"• <b>{html.escape(st.provider)}</b>: {state} | {cfg} | {html.escape(health)}"
        )

    await _safe_edit(
        callback.message,
        "\n".join(lines),
        admin_providers_keyboard(statuses),
    )
    await callback.answer(tr("Source updated.", "وضعیت منبع به‌روز شد."))


@router.callback_query()
async def cb_unknown_fallback(callback: CallbackQuery) -> None:
    """Handle expired, malformed, or unrecognized callbacks gracefully."""
    await callback.answer(
        tr(
            "This button is invalid or expired. Start a new search.",
            "این دکمه معتبر نیست یا منقضی شده. دوباره جست‌وجو کن.",
        ),
        show_alert=True,
    )

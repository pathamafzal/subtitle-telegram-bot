"""Search message handlers and result page rendering."""

from __future__ import annotations

import html
from contextlib import suppress

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardMarkup, Message, User

from app.bot.keyboards.inline import (
    language_choice_keyboard,
    media_selection_keyboard,
    series_picker_keyboard,
    subtitle_results_keyboard,
)
from app.bot.localization import match_explanation, subtitle_language, tr, user_error
from app.bot.middlewares.context import ServiceContainer
from app.bot.states.search import SearchStates
from app.core.exceptions import (
    AllProvidersFailedError,
    CallbackExpiredError,
    RateLimitExceededError,
)
from app.core.logging import get_logger
from app.schemas.media import MediaCandidate, MediaType, ParsedQuery
from app.schemas.search import SearchSessionState
from app.schemas.subtitle import SubtitleResult

logger = get_logger(__name__)

router = Router(name="search")


def search_title(session: SearchSessionState) -> str:
    title = (
        session.selected_media.title if session.selected_media else session.parsed_query.clean_title
    )
    title = f"<b>{html.escape(title[:200])}</b>"
    parsed = session.parsed_query
    if parsed.season is not None and parsed.episode is not None:
        return f"{title} · <code>S{parsed.season:02d}E{parsed.episode:02d}</code>"
    if parsed.season is not None:
        return f"{title} · {tr('Season', 'فصل')} {parsed.season}"
    return title


def build_series_picker(
    session: SearchSessionState, *, season: int | None, page: int = 0
) -> tuple[str, InlineKeyboardMarkup | None]:
    assert session.selected_media is not None
    title = html.escape(session.selected_media.title[:200])
    episodes = session.series_episodes
    requested_episode = session.parsed_query.episode
    header = f"<b>{title}</b>"
    if season is None and requested_episode is not None:
        episodes = {
            number: choices for number, choices in episodes.items() if requested_episode in choices
        }
        prompt = (
            tr(
                f"Which season is episode {requested_episode} from?",
                f"قسمت {requested_episode} از کدوم فصله؟",
            )
            if episodes
            else tr(
                f"Send the season for episode {requested_episode}, e.g. <code>S02</code>.",
                f"فصلِ قسمت {requested_episode} رو بفرست، مثلاً <code>S02</code>.",
            )
        )
    elif season is None and episodes:
        prompt = tr("Choose a season.", "فصل رو انتخاب کن.")
    elif season is not None and episodes.get(season):
        header += f" · {tr('Season', 'فصل')} {season}"
        prompt = tr("Choose an episode.", "قسمت رو انتخاب کن.")
    else:
        prompt = tr(
            "The episode list is unavailable. Send the title with an episode like "
            "<code>S01E05</code>, or use the button below.",
            "فهرست قسمت‌ها در دسترس نیست. اسم سریال رو همراه شمارهٔ قسمت، مثل "
            "<code>S01E05</code>، بفرست یا از دکمهٔ پایین استفاده کن.",
        )
    return f"{header}\n\n{prompt}", series_picker_keyboard(
        session.session_id, episodes, season, page, allow_whole_series=requested_episode is None
    )


async def remember_series_picker(
    container: ServiceContainer, chat_id: int, session: SearchSessionState, season: int | None
) -> None:
    await container.cache.set_json(
        "series_picker",
        f"{chat_id}:{session.telegram_user_id}",
        {"session_id": session.session_id, "season": season},
        ttl_seconds=container.settings.cache_ttl_callback_seconds,
    )


async def present_selected_media(
    *,
    status_message: Message,
    session: SearchSessionState,
    container: ServiceContainer,
    username: str | None,
) -> None:
    selected = session.selected_media
    if (
        selected is not None
        and selected.media_type == MediaType.TV
        and (session.parsed_query.season is None or session.parsed_query.episode is None)
    ):
        episodes = await container.media_service.get_series_episodes(selected)
        session = session.model_copy(update={"series_episodes": episodes})
        await container.search_service.save_session(session)
        season = session.parsed_query.season
        if season is None and session.parsed_query.episode is None and len(episodes) == 1:
            season = next(iter(episodes))
        await remember_series_picker(container, status_message.chat.id, session, season)
        text, keyboard = build_series_picker(session, season=season)
        await status_message.edit_text(text, reply_markup=keyboard)
        return
    if selected is not None and selected.media_type == MediaType.TV:
        await remember_series_picker(
            container, status_message.chat.id, session, session.parsed_query.season
        )
    await execute_and_present_search(
        status_message=status_message, session=session, container=container, username=username
    )


def build_language_prompt_text(session: SearchSessionState) -> str:
    """Render search summary and ask user to choose Persian or English."""
    year = (
        session.selected_media.release_year
        if session.selected_media
        else session.parsed_query.release_year
    )
    header = search_title(session) + (f" ({year})" if year else "")

    fa_count = len(session.results_by_language.get("fa", []))
    en_count = len(session.results_by_language.get("en", []))
    lines = [
        header,
        "",
        tr(
            f"Found <b>{fa_count}</b> Persian and <b>{en_count}</b> English subtitles.",
            f"<b>{fa_count}</b> زیرنویس فارسی و <b>{en_count}</b> زیرنویس انگلیسی پیدا کردم.",
        ),
        tr("Choose a subtitle language.", "زبان زیرنویس رو انتخاب کن تا نتیجه‌ها رو ببینی."),
    ]

    failed_providers = [s.provider for s in session.provider_summaries if not s.succeeded]
    if failed_providers:
        failed_list = ", ".join(html.escape(p) for p in failed_providers)
        lines.append(
            tr(
                f"\n<i>Some sources did not respond: {failed_list}</i>",
                f"\n<i>بعضی منابع پاسخ ندادند: {failed_list}</i>",
            )
        )
    return "\n".join(lines)


def collect_results_for_lang(session: SearchSessionState, lang: str) -> list[SubtitleResult]:
    if lang == "all":
        merged = [
            *session.results_by_language.get("fa", []),
            *session.results_by_language.get("en", []),
        ]
        merged.sort(key=lambda r: r.match_score, reverse=True)
        return merged
    return session.results_by_language.get(lang, [])


def build_results_page_text_and_markup(
    session: SearchSessionState,
    *,
    lang: str,
    page: int,
    per_page: int,
) -> tuple[str, InlineKeyboardMarkup]:
    items = collect_results_for_lang(session, lang)
    total_items = len(items)
    lang_label = (
        tr("Persian & English", "فارسی و انگلیسی") if lang == "all" else subtitle_language(lang)
    )

    escaped_lang = html.escape(lang_label)
    label = tr(f"{escaped_lang} Subtitles", f"زیرنویس {escaped_lang}")
    header = f"{search_title(session)} — <b>{label}</b>"
    row_budget = 3950 - len(header) - 100
    pages: list[list[str]] = [[]]
    page_length = 0

    for idx, item in enumerate(items, start=1):
        provenance = ", ".join(item.provenance or [item.provider])
        meta_bits: list[str] = [
            f"{tr('Format', 'قالب')}: <code>.{html.escape(item.file_format[:16])}</code>",
            f"{tr('Score', 'امتیاز')}: <b>{item.match_score:.1f}/100</b>",
        ]
        if item.resolution:
            meta_bits.append(
                f"{tr('Resolution', 'وضوح')}: <code>{html.escape(item.resolution[:24])}</code>"
            )
        if item.fps is not None:
            meta_bits.append(f"{tr('FPS', 'فریم‌برثانیه')}: <code>{item.fps:g}</code>")
        if item.source_type:
            meta_bits.append(
                f"{tr('Source', 'نسخه')}: <code>{html.escape(item.source_type[:32])}</code>"
            )

        extra_flags: list[str] = []
        if item.metadata.get("moviehash_match"):
            extra_flags.append(tr("Hash match", "تطابق فایل"))
        if item.metadata.get("from_trusted"):
            extra_flags.append(tr("Trusted uploader", "بارگذار معتبر"))
        if item.metadata.get("hearing_impaired"):
            extra_flags.append(tr("Hearing impaired", "ویژهٔ کم‌شنوایان"))
        if item.metadata.get("ai_translated"):
            extra_flags.append(tr("AI translation", "ترجمه با هوش مصنوعی"))
        if item.metadata.get("machine_translated"):
            extra_flags.append(tr("Machine translation", "ترجمهٔ ماشینی"))

        row_lines = [
            f"<b>#{idx}</b> [{html.escape(subtitle_language(item.language))}] "
            f"<code>{html.escape(item.release_name[:85])}</code>",
            f"    {tr('Provider', 'منبع')}: <b>{html.escape(provenance[:80])}</b>"
            f" | {' | '.join(meta_bits)}",
        ]
        if extra_flags:
            row_lines.append(f"    {tr('Notes', 'ویژگی‌ها')}: {tr(', ', '، ').join(extra_flags)}")
        if item.score_breakdown and item.score_breakdown.explanation:
            row_lines.append(
                f"    <i>{html.escape(match_explanation(item.score_breakdown)[:110])}</i>"
            )
        row = "\n".join(row_lines)
        row_length = len(row) + 1
        if pages[-1] and (
            len(pages[-1]) >= max(1, per_page) or page_length + row_length > row_budget
        ):
            pages.append([])
            page_length = 0
        pages[-1].append(row)
        page_length += row_length

    total_pages = len(pages)
    safe_page = max(0, min(page, total_pages - 1))
    start = sum(len(rows) for rows in pages[:safe_page])
    end = start + len(pages[safe_page])
    page_items = items[start:end]
    shown = f"{start + 1 if page_items else 0}–{end}"
    summary = tr(
        f"Showing {shown} of {total_items} (Page {safe_page + 1}/{total_pages})",
        f"نتیجه‌های {shown} از {total_items} (صفحهٔ {safe_page + 1} از {total_pages})",
    )
    text = "\n".join([header, summary, "", *pages[safe_page]])

    has_other = (
        len(session.results_by_language.get("fa", [])) > 0
        and len(session.results_by_language.get("en", [])) > 0
    )
    markup = subtitle_results_keyboard(
        session.session_id,
        lang=lang,
        items=page_items,
        page=safe_page,
        total_pages=total_pages,
        start_index=start,
        has_other_languages=has_other,
    )
    return text, markup


async def execute_and_present_search(
    *,
    status_message: Message,
    session: SearchSessionState,
    container: ServiceContainer,
    username: str | None,
) -> None:
    """Run provider aggregation and update the loading message with interactive choices."""
    user_langs = await container.user_service.get_preferred_languages(session.telegram_user_id)
    try:
        updated_session, response = await container.search_service.run_search_for_session(
            session,
            languages=user_langs,
            username=username,
        )
    except AllProvidersFailedError:
        await status_message.edit_text(
            tr(
                "Subtitle sources are unavailable right now. Please try again later.",
                "منابع زیرنویس فعلاً در دسترس نیستند. کمی بعد دوباره امتحان کن.",
            )
        )
        return
    except Exception:
        logger.exception("Unexpected error during search execution")
        await status_message.edit_text(
            tr(
                "The search couldn’t be completed. Please try again.",
                "جست‌وجو کامل نشد. دوباره امتحان کن.",
            )
        )
        return

    if not response.all_results:
        title = search_title(updated_session)
        await status_message.edit_text(
            tr(
                f"I couldn’t find subtitles for {title} in your selected languages.\n\n"
                "Try adding the release year, an episode like <code>S01E05</code>, or an IMDb ID.",
                f"برای {title} به زبان‌های انتخابی‌ات زیرنویسی پیدا نکردم.\n\n"
                "سال انتشار، شمارهٔ قسمت مثل <code>S01E05</code> یا شناسهٔ IMDb رو هم بفرست.",
            )
        )
        return

    fa_count = len(updated_session.results_by_language.get("fa", []))
    en_count = len(updated_session.results_by_language.get("en", []))

    # Jump directly when the user selected a single language preference and results exist.
    if len(user_langs) == 1 and (fa_count > 0 or en_count > 0):
        only_lang = user_langs[0]
        if updated_session.results_by_language.get(only_lang):
            text, markup = build_results_page_text_and_markup(
                updated_session,
                lang=only_lang,
                page=0,
                per_page=container.settings.results_per_page,
            )
            await status_message.edit_text(text, reply_markup=markup)
            return

    prompt_text = build_language_prompt_text(updated_session)
    markup = language_choice_keyboard(
        updated_session.session_id,
        counts={"fa": fa_count, "en": en_count},
    )
    await status_message.edit_text(prompt_text, reply_markup=markup)


async def process_search_query(
    message: Message,
    raw_query: str,
    container: ServiceContainer,
    *,
    resolved: tuple[ParsedQuery, MediaCandidate] | None = None,
    requested_by: User | None = None,
) -> None:
    """Validate rate limit, parse query, disambiguate if needed, and search."""
    user = requested_by or message.from_user
    if user is None:
        return

    cleaned = raw_query.strip()
    if len(cleaned) < 2 or len(cleaned) > 250:
        await message.answer(
            tr(
                "Send a movie or series title between 2 and 250 characters.",
                "نام فیلم یا سریال رو بین ۲ تا ۲۵۰ کاراکتر وارد کن.",
            )
        )
        return

    try:
        await container.rate_limiter.enforce_user_search(
            user.id, container.settings.rate_limit_user_search_per_minute
        )
    except RateLimitExceededError as exc:
        await message.answer(user_error(exc))
        return

    await container.user_service.ensure_user(user.id, username=user.username)

    if resolved is None:
        coordinates = container.media_service.parse_series_coordinates(cleaned)
        picker_key = f"{message.chat.id}:{user.id}"
        if coordinates is not None:
            picker = await container.cache.get_json("series_picker", picker_key)
            previous = None
            if isinstance(picker, dict) and isinstance(picker.get("session_id"), str):
                with suppress(CallbackExpiredError):
                    previous = await container.search_service.get_session(
                        picker["session_id"], telegram_user_id=user.id
                    )
            if previous is None or previous.selected_media is None:
                await message.answer(
                    tr(
                        "Send the series title first, or include it with the season and episode.",
                        "اول اسم سریال رو بفرست یا اسم سریال رو همراه شمارهٔ فصل و قسمت بنویس.",
                    )
                )
                return

            season, episode = coordinates
            if season is None:
                season = picker.get("season")
            elif episode is None and previous.parsed_query.season is None:
                episode = previous.parsed_query.episode
            parsed = previous.parsed_query.model_copy(
                update={"media_type": MediaType.TV, "season": season, "episode": episode}
            )
            candidate = previous.selected_media
            candidates = [candidate]
            resolved = (parsed, candidate)
            await remember_series_picker(container, message.chat.id, previous, season)
        else:
            await container.cache.delete("series_picker", picker_key)
            parsed, candidates = await container.search_service.prepare_search(cleaned)
    else:
        parsed, candidate = resolved
        candidates = [candidate]
    session = await container.search_service.create_session(
        telegram_user_id=user.id,
        raw_query=parsed.raw_query,
        parsed=parsed,
        candidates=candidates,
    )

    needs_confirmation = len(candidates) > 1 or (
        len(candidates) == 1
        and candidates[0].source != "parser"
        and (
            candidates[0].title.casefold() != parsed.clean_title.casefold()
            or (parsed.release_year and candidates[0].release_year != parsed.release_year)
        )
    )
    if resolved is None and needs_confirmation:
        title = html.escape(parsed.clean_title)
        await message.answer(
            tr(
                f"Which title did you mean by <b>{title}</b>?\n"
                "If it’s missing, send a longer name or include the release year.",
                f"منظورت از <b>{title}</b> کدوم عنوانه؟\n"
                "اگر توی فهرست نیست، اسم کامل‌تر یا سال انتشار رو بفرست.",
            ),
            reply_markup=media_selection_keyboard(session.session_id, candidates),
        )
        return

    title = search_title(session)
    loading = await message.answer(
        tr(
            f"Looking up {title}…",
            f"دارم {title} رو بررسی می‌کنم…",
        )
    )
    await present_selected_media(
        status_message=loading,
        session=session,
        container=container,
        username=user.username,
    )


@router.message(StateFilter(SearchStates.waiting_for_query), F.text)
async def handle_waiting_search_input(
    message: Message, state: FSMContext, container: ServiceContainer
) -> None:
    await state.clear()
    await process_search_query(message, message.text or "", container)


@router.message(F.text & ~F.text.startswith("/"))
async def handle_text_query(
    message: Message, state: FSMContext, container: ServiceContainer
) -> None:
    await state.clear()
    await process_search_query(message, message.text or "", container)

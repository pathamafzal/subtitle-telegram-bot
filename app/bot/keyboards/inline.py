"""Inline keyboards with compact callback payloads (<64 bytes)."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.bot.localization import subtitle_language, tr
from app.schemas.media import MediaCandidate, MediaType
from app.schemas.subtitle import ProviderHealthStatus, SubtitleResult


def _cb(data: str) -> str:
    """Assert callback data obeys Telegram's 64-byte limit."""
    encoded = data.encode("utf-8")
    if len(encoded) > 64:
        raise ValueError(f"Callback payload exceeds 64 bytes: {len(encoded)} ({data})")
    return data


def interface_language_keyboard(telegram_user_id: int, payload: str = "") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="فارسی", callback_data=_cb(f"ui:fa:{telegram_user_id}:{payload}")
                ),
                InlineKeyboardButton(
                    text="English", callback_data=_cb(f"ui:en:{telegram_user_id}:{payload}")
                ),
            ]
        ]
    )


def media_label(candidate: MediaCandidate, *, max_length: int = 64) -> str:
    year = f" ({candidate.release_year})" if candidate.release_year else ""
    kind = {
        MediaType.MOVIE: tr(" · Movie", " · فیلم"),
        MediaType.TV: tr(" · Series", " · سریال"),
    }.get(candidate.media_type, "")
    return candidate.title[: max_length - len(year + kind)] + year + kind


def media_selection_keyboard(
    session_id: str, candidates: list[MediaCandidate]
) -> InlineKeyboardMarkup:
    """Build inline buttons for disambiguating multiple media matches."""
    builder = InlineKeyboardBuilder()
    for idx, cand in enumerate(candidates[:6]):
        builder.row(
            InlineKeyboardButton(
                text=media_label(cand),
                callback_data=_cb(f"med:{session_id}:{idx}"),
            )
        )
    return builder.as_markup()


def language_choice_keyboard(
    session_id: str,
    *,
    counts: dict[str, int],
) -> InlineKeyboardMarkup:
    """Prompt user to choose Persian or English results for the current search."""
    builder = InlineKeyboardBuilder()
    fa_count = counts.get("fa", 0)
    en_count = counts.get("en", 0)

    buttons: list[InlineKeyboardButton] = []
    if fa_count > 0:
        buttons.append(
            InlineKeyboardButton(
                text=f"{subtitle_language('fa')} ({fa_count})",
                callback_data=_cb(f"lng:{session_id}:fa"),
            )
        )
    if en_count > 0:
        buttons.append(
            InlineKeyboardButton(
                text=f"{subtitle_language('en')} ({en_count})",
                callback_data=_cb(f"lng:{session_id}:en"),
            )
        )
    if buttons:
        builder.row(*buttons)
    if fa_count > 0 and en_count > 0:
        builder.row(
            InlineKeyboardButton(
                text=f"{tr('Show both', 'هر دو زبان')} ({fa_count + en_count})",
                callback_data=_cb(f"lng:{session_id}:all"),
            )
        )
    return builder.as_markup()


def series_picker_keyboard(
    session_id: str,
    episodes_by_season: dict[int, list[int]],
    season: int | None,
    page: int,
    *,
    allow_whole_series: bool = True,
) -> InlineKeyboardMarkup | None:
    builder = InlineKeyboardBuilder()
    prefix = f"tv:{session_id}"
    if season is None:
        numbers = sorted(episodes_by_season)
        options = [
            InlineKeyboardButton(
                text=f"{tr('Season', 'فصل')} {number}",
                callback_data=_cb(f"{prefix}:season:{number}"),
            )
            for number in numbers
        ]
        page_callback = f"{prefix}:seasons"
    else:
        options = [
            InlineKeyboardButton(
                text=f"{tr('Episode', 'قسمت')} {number}",
                callback_data=_cb(f"{prefix}:episode:{season}:{number}"),
            )
            for number in episodes_by_season.get(season, [])
        ]
        page_callback = f"{prefix}:episodes:{season}"

    page_size = 12
    last_page = max(0, (len(options) - 1) // page_size)
    page = max(0, min(page, last_page))
    for start in range(page * page_size, min((page + 1) * page_size, len(options)), 3):
        builder.row(*options[start : start + 3])
    if last_page > 0:
        navigation = []
        if page > 0:
            navigation.append(
                InlineKeyboardButton(
                    text=tr("Previous", "قبلی"), callback_data=_cb(f"{page_callback}:{page - 1}")
                )
            )
        if page < last_page:
            navigation.append(
                InlineKeyboardButton(
                    text=tr("Next", "بعدی"), callback_data=_cb(f"{page_callback}:{page + 1}")
                )
            )
        builder.row(*navigation)

    if season is not None:
        builder.row(
            InlineKeyboardButton(
                text=tr("Search the whole season", "جست‌وجوی کل فصل"),
                callback_data=_cb(f"{prefix}:pack:{season}"),
            )
        )
        if episodes_by_season:
            builder.row(
                InlineKeyboardButton(
                    text=tr("Change season", "تغییر فصل"),
                    callback_data=_cb(f"{prefix}:seasons:0"),
                )
            )
    elif not options and allow_whole_series:
        builder.row(
            InlineKeyboardButton(
                text=tr("Search the whole series", "جست‌وجوی کل سریال"),
                callback_data=_cb(f"{prefix}:all"),
            )
        )

    if options:
        builder.row(
            InlineKeyboardButton(
                text=tr("Episode data: TVmaze", "اطلاعات فصل و قسمت: TVmaze"),
                url="https://www.tvmaze.com/",
            )
        )
    return builder.as_markup() if builder.export() else None


def subtitle_results_keyboard(
    session_id: str,
    *,
    lang: str,
    items: list[SubtitleResult],
    page: int,
    total_pages: int,
    start_index: int,
    has_other_languages: bool = True,
) -> InlineKeyboardMarkup:
    """Build download buttons for current page + pagination + language switch."""
    builder = InlineKeyboardBuilder()

    for offset, item in enumerate(items):
        display_num = start_index + offset + 1
        lang_tag = subtitle_language(item.language)
        fmt_tag = item.file_format.upper()
        short_rel = item.release_name[:28]
        btn_text = f"#{display_num} [{lang_tag}/{fmt_tag}] {short_rel} ({item.match_score:.0f}%)"
        builder.row(
            InlineKeyboardButton(
                text=btn_text[:64],
                callback_data=_cb(f"dl:{session_id}:{item.result_id}"),
            )
        )

    nav_buttons: list[InlineKeyboardButton] = []
    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(
                text=tr("Previous", "قبلی"),
                callback_data=_cb(f"pg:{session_id}:{lang}:{page - 1}"),
            )
        )
    nav_buttons.append(
        InlineKeyboardButton(
            text=f"{page + 1}/{max(1, total_pages)}",
            callback_data="noop",
        )
    )
    if page + 1 < total_pages:
        nav_buttons.append(
            InlineKeyboardButton(
                text=tr("Next", "بعدی"),
                callback_data=_cb(f"pg:{session_id}:{lang}:{page + 1}"),
            )
        )
    builder.row(*nav_buttons)

    if has_other_languages:
        builder.row(
            InlineKeyboardButton(
                text=tr("Subtitle language", "زبان زیرنویس"),
                callback_data=_cb(f"lng:{session_id}:menu"),
            )
        )

    return builder.as_markup()


def user_language_preference_keyboard(
    current_langs: list[str], *, show_interface: bool = False
) -> InlineKeyboardMarkup:
    """Build inline buttons for /language and /settings preference selection."""
    current_set = set(current_langs)
    builder = InlineKeyboardBuilder()
    options = [
        ("fa", tr("Persian only", "فقط فارسی")),
        ("en", tr("English only", "فقط انگلیسی")),
        ("both", tr("Both languages", "هر دو زبان")),
    ]
    row: list[InlineKeyboardButton] = []
    for code, label in options:
        selected = (code == "both" and current_set == {"fa", "en"}) or (
            code != "both" and current_set == {code}
        )
        prefix = "[x] " if selected else ""
        row.append(
            InlineKeyboardButton(
                text=f"{prefix}{label}",
                callback_data=_cb(f"pref:lang:{code}"),
            )
        )
    builder.row(*row)
    if show_interface:
        builder.row(
            InlineKeyboardButton(
                text=tr("Change interface language", "تغییر زبان ربات"),
                callback_data="ui:menu",
            )
        )
    return builder.as_markup()


def admin_providers_keyboard(statuses: list[ProviderHealthStatus]) -> InlineKeyboardMarkup:
    """Build enable/disable toggle buttons for /admin_providers."""
    builder = InlineKeyboardBuilder()
    for status in statuses:
        action = "off" if status.enabled else "on"
        action_label = tr("Disable", "غیرفعال‌کردن") if status.enabled else tr("Enable", "فعال‌کردن")
        state_label = tr("On", "فعال") if status.enabled else tr("Off", "غیرفعال")
        builder.row(
            InlineKeyboardButton(
                text=f"{status.provider} [{state_label}] -> {action_label}",
                callback_data=_cb(f"adm:prov:{status.provider}:{action}"),
            )
        )
    return builder.as_markup()


def format_language_summary(langs: list[str]) -> str:
    return tr(", ", "، ").join(subtitle_language(code) for code in langs)

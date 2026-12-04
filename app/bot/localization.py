"""Interface language for the current Telegram update."""

from contextvars import ContextVar

from app.core.exceptions import (
    ArchiveSecurityError,
    CallbackExpiredError,
    DeliveryError,
    EpisodeNotFoundError,
    FileTooLargeError,
    InvalidSubtitleError,
    ProviderQuotaExceededError,
    ProviderRateLimitError,
    RateLimitExceededError,
    UnauthorizedAdminError,
)
from app.schemas.subtitle import ScoreBreakdown
from app.utils.language import language_display_name

interface_language: ContextVar[str] = ContextVar("interface_language", default="en")


def tr(english: str, persian: str) -> str:
    return persian if interface_language.get() == "fa" else english


def subtitle_language(code: str) -> str:
    return tr(language_display_name(code), {"fa": "فارسی", "en": "انگلیسی"}.get(code, code))


def match_explanation(score: ScoreBreakdown) -> str:
    persian = (
        "بعضی مشخصات با فایل ویدیو مطابقت دارند."
        if score.verified_compatibility
        else "سازگاری بر اساس اطلاعات موجود تخمین زده شده."
    )
    return tr(score.explanation, persian)


def user_error(error: Exception) -> str:
    if isinstance(error, RateLimitExceededError):
        seconds = int(error.retry_after)
        return tr(
            error.user_message,
            f"درخواست‌ها زیاد شده. لطفاً {seconds} ثانیه صبر کن و دوباره امتحان کن.",
        )
    if isinstance(error, CallbackExpiredError):
        return tr(
            "This menu has expired or belongs to another user. Start a new search.",
            "این منو منقضی شده یا برای کاربر دیگری است. دوباره جست‌وجو کن.",
        )
    if isinstance(error, UnauthorizedAdminError):
        return tr("This action is for admins only.", "این گزینه فقط برای مدیران ربات است.")
    return tr("Something went wrong. Please try again.", "مشکلی پیش آمد. دوباره امتحان کن.")


def download_error(error: Exception) -> str:
    if isinstance(error, DeliveryError):
        return tr(
            "I got the subtitle, but Telegram couldn’t send it. Please try again.",
            "زیرنویس رو گرفتم، ولی ارسالش در تلگرام ناموفق بود. دوباره امتحان کن.",
        )
    if isinstance(error, EpisodeNotFoundError):
        return tr(
            "This archive doesn’t contain an identifiable file for the selected episode.",
            "فایل قسمت انتخاب‌شده رو توی این بسته پیدا نکردم. یک نتیجهٔ دیگه رو امتحان کن.",
        )
    if isinstance(error, FileTooLargeError):
        return tr("This file is too large.", "حجم این فایل از حد مجاز بیشتره.")
    if isinstance(error, (InvalidSubtitleError, ArchiveSecurityError)):
        return tr(
            "This file didn’t pass subtitle validation. Try another result.",
            "این فایل به‌عنوان زیرنویس معتبر شناخته نشد. یک نتیجهٔ دیگه رو امتحان کن.",
        )
    if isinstance(error, (ProviderQuotaExceededError, ProviderRateLimitError)):
        return tr(
            "This source has reached its download limit. Try later or choose another source.",
            "این منبع فعلاً به سقف دانلود رسیده. بعداً امتحان کن یا منبع دیگه‌ای رو انتخاب کن.",
        )
    return tr(
        "I couldn’t get this subtitle from its source. Try again or choose another result.",
        "نتونستم این فایل رو از منبع زیرنویس بگیرم. دوباره امتحان کن یا یک نتیجهٔ دیگه رو بزن.",
    )

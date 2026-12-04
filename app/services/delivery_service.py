"""Telegram subtitle file delivery service with error handling."""

from __future__ import annotations

import asyncio
import html

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.types import BufferedInputFile

from app.bot.localization import match_explanation, subtitle_language, tr
from app.core.exceptions import DeliveryError
from app.core.logging import get_logger
from app.database.repositories.report_repository import ReportRepository
from app.database.session import DatabaseManager
from app.schemas.subtitle import DownloadedSubtitle, SubtitleResult

logger = get_logger(__name__)


class DeliveryService:
    """Delivers validated subtitle files directly to Telegram users."""

    def __init__(self, *, db: DatabaseManager | None = None) -> None:
        self.db = db

    def build_caption(self, result: SubtitleResult, downloaded: DownloadedSubtitle) -> str:
        """Build HTML-escaped caption summarizing subtitle metadata and provenance."""
        lang_name = subtitle_language(downloaded.language)
        provenance = ", ".join(result.provenance or [downloaded.provider])
        fmt_esc = html.escape(downloaded.file_format)
        lines = [
            f"<b>{html.escape(result.title)}</b>",
            f"{tr('Language', 'زبان')}: <b>{html.escape(lang_name)}</b> | "
            f"{tr('Format', 'قالب')}: <code>.{fmt_esc}</code>",
            f"{tr('Release', 'نسخه')}: <code>{html.escape(result.release_name[:120])}</code>",
            f"{tr('Match score', 'امتیاز تطابق')}: <b>{result.match_score:.1f}/100</b> | "
            f"{tr('Source', 'منبع')}: {html.escape(provenance)}",
        ]
        if result.score_breakdown and result.score_breakdown.explanation:
            lines.append(f"<i>{html.escape(match_explanation(result.score_breakdown)[:200])}</i>")
        return "\n".join(lines)

    async def send_subtitle(
        self,
        *,
        bot: Bot,
        chat_id: int,
        result: SubtitleResult,
        downloaded: DownloadedSubtitle,
    ) -> None:
        """Send subtitle file as a Telegram document, handling transient upload errors."""
        input_file = BufferedInputFile(downloaded.content, filename=downloaded.file_name)
        caption = self.build_caption(result, downloaded)

        for attempt in range(2):
            try:
                await bot.send_document(
                    chat_id=chat_id,
                    document=input_file,
                    caption=caption,
                    parse_mode="HTML",
                )
                return
            except TelegramRetryAfter as exc:
                if attempt == 0 and exc.retry_after <= 15:
                    await asyncio.sleep(exc.retry_after)
                    continue
                await self._log_delivery_failure(chat_id, downloaded.provider, str(exc))
                raise DeliveryError(
                    f"Telegram rate limit during upload: retry after {exc.retry_after}s",
                    user_message=(
                        "Telegram is temporarily rate-limiting uploads. Please retry shortly."
                    ),
                ) from exc
            except (TelegramBadRequest, TelegramNetworkError) as exc:
                await self._log_delivery_failure(chat_id, downloaded.provider, str(exc))
                raise DeliveryError(
                    f"Telegram upload failed: {exc}",
                    user_message="Failed to send the subtitle file via Telegram. Please try again.",
                ) from exc
            except Exception as exc:
                await self._log_delivery_failure(chat_id, downloaded.provider, str(exc))
                raise DeliveryError(
                    f"Unexpected Telegram delivery error: {exc}",
                    user_message="An unexpected error occurred while sending the file.",
                ) from exc

    async def _log_delivery_failure(self, chat_id: int, provider_name: str, message: str) -> None:
        logger.error("Telegram delivery failed for chat_id=%s: %s", chat_id, message)
        if self.db is None:
            return
        try:
            async with self.db.session() as session:
                repo = ReportRepository(session)
                await repo.create_report(
                    category="delivery_error",
                    severity="error",
                    provider_name=provider_name,
                    message=message[:1000],
                    details_json={"chat_id": chat_id},
                )
        except Exception as exc:
            logger.debug("Failed to persist delivery failure report: %s", exc)

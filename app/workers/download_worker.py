"""ARQ background worker task for subtitle downloads and validation."""

from __future__ import annotations

from typing import Any

from app.core.logging import get_logger
from app.schemas.subtitle import SubtitleResult

logger = get_logger(__name__)


async def run_background_download(
    ctx: dict[str, Any],
    *,
    subtitle_payload: dict[str, Any],
    telegram_user_id: int,
    username: str | None = None,
    season: int | None = None,
    episode: int | None = None,
) -> dict[str, Any]:
    """Download and validate a subtitle in the background worker."""
    download_service = ctx["download_service"]
    result = SubtitleResult.model_validate(subtitle_payload)
    downloaded = await download_service.download_and_validate(
        result,
        telegram_user_id=telegram_user_id,
        username=username,
        season=season,
        episode=episode,
    )
    await download_service.record_download_outcome(
        telegram_user_id=telegram_user_id,
        username=username,
        downloaded=downloaded,
        status="validated",
    )
    logger.info(
        "Background download validated '%s' (%d bytes) from %s",
        downloaded.file_name,
        downloaded.file_size_bytes,
        downloaded.provider,
    )
    return {
        "provider": downloaded.provider,
        "provider_file_id": downloaded.provider_file_id,
        "language": downloaded.language,
        "file_name": downloaded.file_name,
        "file_format": downloaded.file_format,
        "file_size_bytes": downloaded.file_size_bytes,
        "from_cache": downloaded.from_cache,
    }

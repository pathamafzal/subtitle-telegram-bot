"""Subtitle download, validation, archive handling, and cleanup service."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from app.core.cache import CacheManager
from app.core.config import Settings
from app.core.exceptions import ProviderError, SecurityError, SubtitleBotError, ValidationError
from app.core.logging import get_logger
from app.core.security import ensure_safe_temp_dir, sanitize_filename
from app.database.repositories.download_repository import DownloadRepository
from app.database.repositories.provider_repository import ProviderRepository
from app.database.repositories.report_repository import ReportRepository
from app.database.repositories.user_repository import UserRepository
from app.database.session import DatabaseManager
from app.providers.registry import ProviderRegistry
from app.schemas.subtitle import DownloadedSubtitle, SubtitleResult
from app.utils.archive import extract_best_subtitle_from_zip, validate_zip_archive
from app.utils.subtitle_validator import validate_subtitle_content

logger = get_logger(__name__)


class DownloadService:
    """Downloads, validates, safely processes, and logs subtitle files."""

    def __init__(
        self,
        settings: Settings,
        registry: ProviderRegistry,
        *,
        cache: CacheManager | None = None,
        db: DatabaseManager | None = None,
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.cache = cache
        self.db = db

    async def download_and_validate(
        self,
        result: SubtitleResult,
        *,
        telegram_user_id: int,
        username: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> DownloadedSubtitle:
        """Download and validate a subtitle before it is sent to the user."""
        selected_season = season if season is not None else result.metadata.get("season_number")
        selected_episode = episode if episode is not None else result.metadata.get("episode_number")
        cache_identity = (
            "v2",
            result.provider,
            result.provider_file_id,
            result.language,
            result.download_url,
            season is not None and episode is not None,
            selected_season,
            selected_episode,
        )
        cache_key = hashlib.sha256(json.dumps(cache_identity).encode()).hexdigest()[:32]
        if result.cacheable_file and self.cache is not None:
            cached_bytes = await self.cache.get_bytes("subtitle_file", cache_key)
            if cached_bytes is not None:
                validated = validate_subtitle_content(
                    cached_bytes,
                    expected_format=result.file_format,
                    preferred_language=result.language,
                )
                safe_name = sanitize_filename(
                    f"{result.release_name}.{validated.detected_format}",
                    fallback_stem=f"{result.title}_{result.language}",
                    default_extension=f".{validated.detected_format}",
                )
                downloaded = DownloadedSubtitle(
                    provider=result.provider,
                    provider_file_id=result.provider_file_id,
                    language=result.language,
                    file_name=safe_name,
                    file_format=validated.detected_format,
                    content=validated.utf8_bytes,
                    file_size_bytes=len(validated.utf8_bytes),
                    encoding_used=validated.detected_encoding,
                    from_cache=True,
                    attribution_note=f"Source: {result.provider}",
                )
                return downloaded

        temp_path: Path | None = None

        try:
            raw_download = await self._fetch_from_provider_with_fallback(result)
            content = raw_download.content
            file_name = raw_download.file_name
            file_format = raw_download.file_format
            extracted_from_archive = False

            # Write to a safe temporary file if larger than 512 KB to avoid keeping duplicates,
            # and always clean up in finally block.
            if len(content) > 512 * 1024:
                temp_dir = ensure_safe_temp_dir(self.settings.temp_dir)
                fd, tmp_str = tempfile.mkstemp(dir=temp_dir, prefix="sub_", suffix=".tmp")
                temp_path = Path(tmp_str)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(content)

            if content[:2] == b"PK" or file_format == "zip":
                summary = validate_zip_archive(
                    content,
                    max_entries=self.settings.max_archive_entries,
                    max_uncompressed_bytes=self.settings.max_extracted_archive_size_bytes,
                )
                has_episode = selected_season is not None and selected_episode is not None
                single_file = (
                    len(summary.subtitle_entries) == 1 and not result.metadata.get("full_season")
                )
                if single_file or has_episode:
                    extracted_name, extracted_bytes = extract_best_subtitle_from_zip(
                        content,
                        max_entries=self.settings.max_archive_entries,
                        max_uncompressed_bytes=self.settings.max_extracted_archive_size_bytes,
                        season=selected_season,
                        episode=selected_episode,
                    )
                    content = extracted_bytes
                    file_name = extracted_name
                    file_format = (
                        extracted_name.rsplit(".", 1)[-1].lower()
                        if "." in extracted_name
                        else "srt"
                    )
                    extracted_from_archive = True
                else:
                    # Multi-file season pack with no single episode specified:
                    # deliver validated ZIP directly without unnecessary extraction.
                    safe_zip_name = sanitize_filename(
                        file_name,
                        fallback_stem=f"{result.title}_{result.language}",
                        default_extension=".zip",
                    )
                    return DownloadedSubtitle(
                        provider=raw_download.provider,
                        provider_file_id=raw_download.provider_file_id,
                        language=result.language,
                        file_name=safe_zip_name,
                        file_format="zip",
                        content=content,
                        file_size_bytes=len(content),
                        encoding_used="binary/zip",
                        extracted_from_archive=False,
                        attribution_note=raw_download.attribution_note,
                    )

            validated = validate_subtitle_content(
                content,
                expected_format=file_format,
                preferred_language=result.language,
            )
            safe_name = sanitize_filename(
                file_name,
                fallback_stem=f"{result.title}_{result.language}",
                default_extension=f".{validated.detected_format}",
            )
            final = DownloadedSubtitle(
                provider=raw_download.provider,
                provider_file_id=raw_download.provider_file_id,
                language=result.language,
                file_name=safe_name,
                file_format=validated.detected_format,
                content=validated.utf8_bytes,
                file_size_bytes=len(validated.utf8_bytes),
                encoding_used=validated.detected_encoding,
                extracted_from_archive=extracted_from_archive,
                attribution_note=raw_download.attribution_note,
            )

            if result.cacheable_file and self.cache is not None:
                await self.cache.set_bytes(
                    "subtitle_file",
                    cache_key,
                    final.content,
                    ttl_seconds=self.settings.cache_ttl_downloaded_file_seconds,
                )

            return final

        except SubtitleBotError as exc:
            status = "rejected" if isinstance(exc, (SecurityError, ValidationError)) else "failed"
            await self._record_failed_download(
                telegram_user_id=telegram_user_id,
                username=username,
                result=result,
                error_message=exc.message,
                status=status,
            )
            raise
        except Exception as exc:
            await self._record_failed_download(
                telegram_user_id=telegram_user_id,
                username=username,
                result=result,
                error_message=str(exc),
                status="failed",
            )
            raise
        finally:
            if temp_path is not None and temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    logger.warning("Failed to clean up temporary file %s", temp_path)

    async def _fetch_from_provider_with_fallback(
        self, result: SubtitleResult
    ) -> DownloadedSubtitle:
        provider = self.registry.get(result.provider)
        if provider is None:
            raise ProviderError(
                f"Provider '{result.provider}' is not registered",
                provider_name=result.provider,
            )
        try:
            downloaded = await provider.download(result)
            await self._record_provider_download(
                provider.name, quota_remaining=provider.last_quota_remaining, failed=False
            )
            return downloaded
        except Exception as primary_exc:
            await self._record_provider_download(
                provider.name, quota_remaining=provider.last_quota_remaining, failed=True
            )
            # Try alternate source if deduplication recorded one
            alternates = result.metadata.get("alternate_sources") or []
            for alt in alternates:
                alt_name = alt.get("provider")
                alt_file_id = alt.get("provider_file_id")
                alt_provider = self.registry.get(alt_name) if alt_name else None
                if (
                    alt_provider
                    and alt_provider.enabled
                    and alt_provider.is_configured
                    and alt_file_id
                ):
                    try:
                        alt_meta = alt.get("metadata") or {}
                        if alt_name == "subdl" and "metadata" not in alt:
                            alt_meta = {"n_id": str(alt_file_id)}
                        alt_result = result.model_copy(
                            update={
                                "provider": alt_name,
                                "provider_file_id": str(alt_file_id),
                                "download_url": alt.get("download_url"),
                                "metadata": alt_meta,
                            }
                        )
                        downloaded = await alt_provider.download(alt_result)
                        await self._record_provider_download(
                            alt_name,
                            quota_remaining=alt_provider.last_quota_remaining,
                            failed=False,
                        )
                        return downloaded
                    except Exception as alt_exc:
                        logger.debug("Alternate provider %s failed: %s", alt_name, alt_exc)
                        continue
            raise primary_exc

    async def _record_provider_download(
        self, provider_name: str, *, quota_remaining: int | None, failed: bool
    ) -> None:
        if self.db is None:
            return
        try:
            async with self.db.session() as session:
                prov_repo = ProviderRepository(session)
                await prov_repo.record_usage(
                    provider_name=provider_name,
                    usage_date=datetime.now(UTC).date(),
                    download_requests=1,
                    error_count=1 if failed else 0,
                    quota_remaining=quota_remaining,
                )
        except Exception as exc:
            logger.debug("Failed to record provider download metric: %s", exc)

    async def record_download_outcome(
        self,
        *,
        telegram_user_id: int,
        username: str | None,
        downloaded: DownloadedSubtitle,
        status: Literal["validated", "completed", "delivery_failed"],
    ) -> None:
        """Record the outcome and count deliveries accepted by Telegram."""
        if self.db is None:
            return
        try:
            async with self.db.session() as session:
                user_repo = UserRepository(session)
                dl_repo = DownloadRepository(session)
                user = await user_repo.get_or_create(telegram_user_id, username=username)
                await dl_repo.create_download(
                    user_id=user.id,
                    subtitle_result_id=None,
                    provider_name=downloaded.provider,
                    provider_file_id=downloaded.provider_file_id,
                    language=downloaded.language,
                    file_name=downloaded.file_name[:255],
                    file_format=downloaded.file_format[:16],
                    file_size_bytes=downloaded.file_size_bytes,
                    status=status,
                )
                if status == "completed":
                    await user_repo.increment_download_count(user.id)
        except Exception as exc:
            logger.warning("Failed to record download history: %s", exc)

    async def _record_failed_download(
        self,
        *,
        telegram_user_id: int,
        username: str | None,
        result: SubtitleResult,
        error_message: str,
        status: str,
    ) -> None:
        if self.db is None:
            return
        try:
            async with self.db.session() as session:
                user_repo = UserRepository(session)
                dl_repo = DownloadRepository(session)
                report_repo = ReportRepository(session)
                user = await user_repo.get_or_create(telegram_user_id, username=username)
                await dl_repo.create_download(
                    user_id=user.id,
                    subtitle_result_id=None,
                    provider_name=result.provider,
                    provider_file_id=result.provider_file_id,
                    language=result.language,
                    file_name=sanitize_filename(result.release_name)[:255],
                    file_format=result.file_format[:16],
                    file_size_bytes=0,
                    status=status,
                    error_message=error_message[:1000],
                )
                await report_repo.create_report(
                    category="download_error",
                    severity="warning",
                    user_id=user.id,
                    provider_name=result.provider,
                    message=error_message[:1000],
                )
        except Exception as exc:
            logger.debug("Failed to persist download failure report: %s", exc)

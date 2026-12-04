"""Concurrent multi-provider subtitle search aggregation with caching and isolation."""

from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import UTC, datetime

from app.core.cache import CacheManager
from app.core.config import Settings
from app.core.exceptions import AllProvidersFailedError, ProviderError
from app.core.logging import get_logger
from app.database.repositories.provider_repository import ProviderRepository
from app.database.repositories.report_repository import ReportRepository
from app.database.session import DatabaseManager
from app.providers.base import BaseProvider
from app.providers.registry import ProviderRegistry
from app.schemas.media import MediaCandidate, ParsedQuery
from app.schemas.search import AggregatedSearchResponse, ProviderSearchSummary
from app.schemas.subtitle import SubtitleResult, SubtitleSearchQuery
from app.services.deduplication_service import DeduplicationService
from app.services.ranking_service import RankingService
from app.utils.language import normalize_language_list

logger = get_logger(__name__)


class SubtitleAggregationService:
    """Queries enabled providers concurrently, deduplicates, ranks, and caches results."""

    def __init__(
        self,
        settings: Settings,
        registry: ProviderRegistry,
        ranking_service: RankingService,
        dedup_service: DeduplicationService,
        *,
        cache: CacheManager | None = None,
        db: DatabaseManager | None = None,
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.ranking_service = ranking_service
        self.dedup_service = dedup_service
        self.cache = cache
        self.db = db

    def _build_provider_query(
        self,
        parsed: ParsedQuery,
        selected_media: MediaCandidate | None,
        languages: list[str],
    ) -> SubtitleSearchQuery:
        title = selected_media.title if selected_media else parsed.clean_title
        media_type = (
            selected_media.media_type
            if selected_media and selected_media.media_type != parsed.media_type.UNKNOWN
            else parsed.media_type
        )
        year = selected_media.release_year if selected_media else parsed.release_year
        imdb_id = (selected_media.imdb_id if selected_media else None) or parsed.imdb_id
        tmdb_id = selected_media.tmdb_id if selected_media else None
        release_name = parsed.raw_query if parsed.is_filename_style else None

        return SubtitleSearchQuery(
            query=title,
            languages=normalize_language_list(languages),
            media_type=media_type,
            release_year=year,
            season=parsed.season,
            episode=parsed.episode,
            imdb_id=imdb_id,
            tmdb_id=tmdb_id,
            subdl_id=selected_media.subdl_id if selected_media else None,
            release_name=release_name,
            file_hash=parsed.file_hash,
            resolution=parsed.resolution,
            source_type=parsed.source_type,
            codec=parsed.codec,
            release_group=parsed.release_group,
        )

    def _cache_key(self, query: SubtitleSearchQuery, active_provider_names: list[str]) -> str:
        raw_sig = "|".join(
            [
                "v2",
                query.query.lower(),
                ",".join(sorted(query.languages)),
                query.media_type.value,
                str(query.release_year or ""),
                str(query.season or ""),
                str(query.episode or ""),
                (query.imdb_id or "").lower(),
                str(query.tmdb_id or ""),
                query.subdl_id or "",
                (query.release_name or "").lower(),
                ",".join(sorted(active_provider_names)),
            ]
        )
        return hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:32]

    async def aggregate(
        self,
        parsed: ParsedQuery,
        *,
        selected_media: MediaCandidate | None = None,
        languages: list[str] | None = None,
        bypass_cache: bool = False,
    ) -> AggregatedSearchResponse:
        """Search all active providers, isolate failures, deduplicate, and rank."""
        req_langs = normalize_language_list(languages)
        provider_query = self._build_provider_query(parsed, selected_media, req_langs)
        active_providers = self.registry.active_providers()
        active_names = [p.name for p in active_providers]

        if not active_providers:
            raise AllProvidersFailedError(
                "No subtitle providers are currently enabled and configured.",
                user_message=(
                    "No subtitle providers are currently available. "
                    "Please check provider configuration or try again later."
                ),
            )

        cache_key = self._cache_key(provider_query, active_names)
        if not bypass_cache and self.cache is not None:
            cached_payload = await self.cache.get_json("search", cache_key)
            if isinstance(cached_payload, dict):
                cached_resp = AggregatedSearchResponse.model_validate(cached_payload)
                return cached_resp.model_copy(update={"cache_hit": True})

        provider_tasks = [
            self._query_single_provider(provider, provider_query) for provider in active_providers
        ]
        outcomes = await asyncio.gather(*provider_tasks)

        raw_results: list[SubtitleResult] = []
        summaries: list[ProviderSearchSummary] = []
        any_succeeded = False

        for summary, items in outcomes:
            summaries.append(summary)
            if summary.succeeded:
                any_succeeded = True
                raw_results.extend(items)

        if not any_succeeded:
            raise AllProvidersFailedError(
                "All enabled subtitle providers failed for this search.",
                user_message=(
                    "All subtitle providers are temporarily unavailable or failed to respond. "
                    "Please try again in a few moments."
                ),
            )

        total_before = len(raw_results)
        scored_initial = self.ranking_service.rank_results(raw_results, provider_query)
        deduped = self.dedup_service.deduplicate(scored_initial)
        ranked_all = self.ranking_service.rank_results(deduped, provider_query)

        # Assign compact deterministic result IDs for inline callbacks
        indexed_results: list[SubtitleResult] = []
        for idx, item in enumerate(ranked_all):
            indexed_results.append(item.model_copy(update={"result_id": f"r{idx}"}))

        ranked_by_lang = self.ranking_service.rank_by_language(indexed_results, provider_query)
        response = AggregatedSearchResponse(
            query=parsed,
            selected_media=selected_media,
            results_by_language=ranked_by_lang,
            all_results=indexed_results,
            provider_summaries=summaries,
            cache_hit=False,
            all_providers_failed=False,
            total_before_dedup=total_before,
            total_after_dedup=len(indexed_results),
        )

        if self.cache is not None:
            ttl = (
                self.settings.cache_ttl_search_seconds
                if indexed_results
                else self.settings.cache_ttl_empty_search_seconds
            )
            await self.cache.set_json(
                "search",
                cache_key,
                response.model_dump(mode="json"),
                ttl_seconds=ttl,
            )

        return response

    async def _query_single_provider(
        self, provider: BaseProvider, query: SubtitleSearchQuery
    ) -> tuple[ProviderSearchSummary, list[SubtitleResult]]:
        start = time.monotonic()
        try:
            items = await provider.search(query)
            latency_ms = int((time.monotonic() - start) * 1000)
            await self._record_provider_metrics(
                provider_name=provider.name,
                latency_ms=latency_ms,
                error_message=None,
                quota_remaining=provider.last_quota_remaining,
            )
            return (
                ProviderSearchSummary(
                    provider=provider.name,
                    succeeded=True,
                    result_count=len(items),
                    latency_ms=latency_ms,
                ),
                items,
            )
        except ProviderError as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            logger.warning("Provider %s search error: %s", provider.name, exc.message)
            await self._record_provider_metrics(
                provider_name=provider.name,
                latency_ms=latency_ms,
                error_message=exc.message,
                quota_remaining=provider.last_quota_remaining,
            )
            return (
                ProviderSearchSummary(
                    provider=provider.name,
                    succeeded=False,
                    latency_ms=latency_ms,
                    error_message=exc.user_message,
                ),
                [],
            )
        except Exception as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            logger.exception("Unexpected error in provider %s search", provider.name)
            await self._record_provider_metrics(
                provider_name=provider.name,
                latency_ms=latency_ms,
                error_message=str(exc),
                quota_remaining=provider.last_quota_remaining,
            )
            return (
                ProviderSearchSummary(
                    provider=provider.name,
                    succeeded=False,
                    latency_ms=latency_ms,
                    error_message="Unexpected provider failure",
                ),
                [],
            )

    async def _record_provider_metrics(
        self,
        *,
        provider_name: str,
        latency_ms: int,
        error_message: str | None,
        quota_remaining: int | None,
    ) -> None:
        if self.db is None:
            return
        try:
            async with self.db.session() as session:
                prov_repo = ProviderRepository(session)
                await prov_repo.record_usage(
                    provider_name=provider_name,
                    usage_date=datetime.now(UTC).date(),
                    search_requests=1,
                    error_count=1 if error_message else 0,
                    latency_ms=latency_ms,
                    quota_remaining=quota_remaining,
                )
                if error_message:
                    await prov_repo.update_health(
                        provider_name,
                        health_status="degraded",
                        last_error=error_message[:500],
                    )
                    report_repo = ReportRepository(session)
                    await report_repo.create_report(
                        category="provider_error",
                        severity="warning",
                        provider_name=provider_name,
                        message=error_message[:1000],
                    )
                else:
                    await prov_repo.update_health(
                        provider_name,
                        health_status="healthy",
                        last_error=None,
                    )
        except Exception as exc:
            logger.debug("Failed to persist provider search metrics: %s", exc)

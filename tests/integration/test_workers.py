"""Integration tests for ARQ background worker functions."""

from __future__ import annotations

import os
import time

import pytest
from app.core.cache import CacheManager
from app.core.config import Settings
from app.database.session import DatabaseManager
from app.providers.base import BaseProvider
from app.providers.registry import ProviderRegistry
from app.schemas.media import ParsedQuery
from app.schemas.subtitle import (
    DownloadedSubtitle,
    ProviderHealthStatus,
    SubtitleResult,
    SubtitleSearchQuery,
)
from app.services.aggregation_service import SubtitleAggregationService
from app.services.deduplication_service import DeduplicationService
from app.services.download_service import DownloadService
from app.services.ranking_service import RankingService
from app.workers.download_worker import run_background_download
from app.workers.maintenance_worker import (
    aggregate_daily_stats,
    cleanup_temp_files,
    refresh_provider_health,
)
from app.workers.search_worker import run_background_search


class WorkerStubProvider(BaseProvider):
    name = "subdl"

    def __init__(self) -> None:
        super().__init__(enabled=True)

    @property
    def is_configured(self) -> bool:
        return True

    async def search(self, query: SubtitleSearchQuery) -> list[SubtitleResult]:
        return [
            SubtitleResult(
                provider="subdl",
                provider_file_id="w1",
                title="Matrix",
                language="en",
                release_name="The.Matrix.1999.1080p",
            )
        ]

    async def download(self, result: SubtitleResult) -> DownloadedSubtitle:
        data = b"1\n00:00:01,000 --> 00:00:03,000\nWake up, Neo.\n"
        return DownloadedSubtitle(
            provider="subdl",
            provider_file_id="w1",
            language="en",
            file_name="The.Matrix.1999.1080p.srt",
            file_format="srt",
            content=data,
            file_size_bytes=len(data),
        )

    async def health_check(self) -> ProviderHealthStatus:
        return self.build_health_snapshot(healthy=True, latency_ms=10)


@pytest.mark.asyncio
async def test_arq_worker_tasks(
    test_settings: Settings, cache_manager: CacheManager, db_manager: DatabaseManager
) -> None:
    registry = ProviderRegistry([WorkerStubProvider()])
    agg = SubtitleAggregationService(
        test_settings,
        registry,
        RankingService(test_settings),
        DeduplicationService(),
        cache=cache_manager,
        db=db_manager,
    )
    dl = DownloadService(test_settings, registry, cache=cache_manager, db=db_manager)

    test_settings.temp_dir.mkdir(parents=True, exist_ok=True)
    stale_file = test_settings.temp_dir / "old.tmp"
    stale_file.write_bytes(b"stale")
    old_ts = time.time() - 3600
    os.utime(stale_file, (old_ts, old_ts))

    ctx = {
        "settings": test_settings,
        "db": db_manager,
        "cache": cache_manager,
        "registry": registry,
        "aggregation_service": agg,
        "download_service": dl,
    }

    search_out = await run_background_search(
        ctx,
        parsed_payload=ParsedQuery(
            raw_query="The Matrix 1999", clean_title="The Matrix"
        ).model_dump(mode="json"),
    )
    assert len(search_out["all_results"]) == 1

    dl_out = await run_background_download(
        ctx,
        subtitle_payload=search_out["all_results"][0],
        telegram_user_id=321,
    )
    assert dl_out["file_name"].endswith(".srt")

    health_list = await refresh_provider_health(ctx)
    assert health_list[0]["healthy"] is True

    stats = await aggregate_daily_stats(ctx)
    assert stats["total_downloads"] == 1

    removed = await cleanup_temp_files(ctx)
    assert removed == 1
    assert not stale_file.exists()

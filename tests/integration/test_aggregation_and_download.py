"""Integration tests for search aggregation, resilience, concurrency, and downloads."""

from __future__ import annotations

import asyncio
import io
import zipfile

import pytest
from app.core.cache import CacheManager
from app.core.config import Settings
from app.core.exceptions import (
    AllProvidersFailedError,
    InvalidSubtitleError,
    ProviderError,
)
from app.database.repositories.download_repository import DownloadRepository
from app.database.repositories.user_repository import UserRepository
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


class StubProvider(BaseProvider):
    def __init__(
        self,
        name: str,
        *,
        results: list[SubtitleResult] | None = None,
        fail_search: bool = False,
        download_bytes: bytes = b"1\n00:00:01,000 --> 00:00:03,000\nHello\n",
    ) -> None:
        super().__init__(enabled=True, max_retries=0)
        self.name = name
        self._results = results or []
        self._fail_search = fail_search
        self._download_bytes = download_bytes

    @property
    def is_configured(self) -> bool:
        return True

    async def search(self, query: SubtitleSearchQuery) -> list[SubtitleResult]:
        if self._fail_search:
            raise ProviderError("Simulated failure", provider_name=self.name, retryable=False)
        return list(self._results)

    async def download(self, result: SubtitleResult) -> DownloadedSubtitle:
        return DownloadedSubtitle(
            provider=self.name,
            provider_file_id=result.provider_file_id,
            language=result.language,
            file_name=f"{result.release_name}.srt",
            file_format="srt",
            content=self._download_bytes,
            file_size_bytes=len(self._download_bytes),
        )

    async def health_check(self) -> ProviderHealthStatus:
        return self.build_health_snapshot(healthy=not self._fail_search)


@pytest.mark.asyncio
async def test_one_provider_fails_while_another_succeeds(
    test_settings: Settings, cache_manager: CacheManager, db_manager: DatabaseManager
) -> None:
    p_fail = StubProvider("opensubtitles", fail_search=True)
    p_ok = StubProvider(
        "subdl",
        results=[
            SubtitleResult(
                provider="subdl",
                provider_file_id="s1",
                title="Dune",
                language="fa",
                release_name="Dune.2021.1080p.WEB-DL",
            )
        ],
    )
    agg = SubtitleAggregationService(
        test_settings,
        ProviderRegistry([p_fail, p_ok]),
        RankingService(test_settings),
        DeduplicationService(),
        cache=cache_manager,
        db=db_manager,
    )
    resp = await agg.aggregate(
        ParsedQuery(raw_query="Dune 2021", clean_title="Dune", release_year=2021)
    )
    assert len(resp.all_results) == 1
    assert any(not s.succeeded and s.provider == "opensubtitles" for s in resp.provider_summaries)
    assert any(s.succeeded and s.provider == "subdl" for s in resp.provider_summaries)


@pytest.mark.asyncio
async def test_all_providers_fail_raises_error(
    test_settings: Settings, cache_manager: CacheManager
) -> None:
    agg = SubtitleAggregationService(
        test_settings,
        ProviderRegistry(
            [
                StubProvider("opensubtitles", fail_search=True),
                StubProvider("subdl", fail_search=True),
            ]
        ),
        RankingService(test_settings),
        DeduplicationService(),
        cache=cache_manager,
    )
    with pytest.raises(AllProvidersFailedError):
        await agg.aggregate(ParsedQuery(raw_query="Dune", clean_title="Dune"))


@pytest.mark.asyncio
async def test_empty_results_cached_and_concurrent_searches(
    test_settings: Settings, cache_manager: CacheManager
) -> None:
    p1 = StubProvider("opensubtitles", results=[])
    p2 = StubProvider("subdl", results=[])
    agg = SubtitleAggregationService(
        test_settings,
        ProviderRegistry([p1, p2]),
        RankingService(test_settings),
        DeduplicationService(),
        cache=cache_manager,
    )
    q = ParsedQuery(raw_query="Nonexistent Movie 2099", clean_title="Nonexistent Movie")
    first = await agg.aggregate(q)
    assert first.all_results == []
    assert first.cache_hit is False

    concurrent = await asyncio.gather(*(agg.aggregate(q) for _ in range(5)))
    assert all(r.cache_hit is True and r.all_results == [] for r in concurrent)


@pytest.mark.asyncio
async def test_invalid_downloaded_file_rejected_and_logged(
    test_settings: Settings, cache_manager: CacheManager, db_manager: DatabaseManager
) -> None:
    bad_provider = StubProvider("subdl", download_bytes=b"MZ\x90\x00not_a_subtitle")
    dl_svc = DownloadService(
        test_settings,
        ProviderRegistry([bad_provider]),
        cache=cache_manager,
        db=db_manager,
    )
    sub = SubtitleResult(
        provider="subdl",
        provider_file_id="bad1",
        title="Bad",
        language="en",
        release_name="Bad.2020",
    )
    with pytest.raises(InvalidSubtitleError):
        await dl_svc.download_and_validate(sub, telegram_user_id=777)

    async with db_manager.session() as session:
        user = await UserRepository(session).get_by_telegram_id(777)
        assert user is not None
        downloads = await DownloadRepository(session).get_user_downloads(user.id)
        assert len(downloads) == 1
        assert downloads[0].status == "rejected"


async def test_episode_cache_and_delivery_count(
    test_settings: Settings, cache_manager: CacheManager, db_manager: DatabaseManager
) -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as pack:
        for episode in (1, 2):
            pack.writestr(
                f"Show.S01E{episode:02d}.srt",
                f"1\n00:00:01,000 --> 00:00:03,000\nEpisode {episode}\n",
            )
    service = DownloadService(
        test_settings,
        ProviderRegistry([StubProvider("subdl", download_bytes=archive.getvalue())]),
        cache=cache_manager,
        db=db_manager,
    )
    result = SubtitleResult(
        provider="subdl",
        provider_file_id="pack",
        title="Show",
        language="en",
        release_name="Show.S01",
    )

    for episode, from_cache in ((1, False), (2, False), (1, True)):
        downloaded = await service.download_and_validate(
            result, telegram_user_id=777, season=1, episode=episode
        )
        assert f"Episode {episode}".encode() in downloaded.content
        assert downloaded.from_cache is from_cache

    async with db_manager.session() as session:
        assert await DownloadRepository(session).count_downloads(status="completed") == 0

    await service.record_download_outcome(
        telegram_user_id=777, username=None, downloaded=downloaded, status="completed"
    )
    async with db_manager.session() as session:
        assert await DownloadRepository(session).count_downloads(status="completed") == 1
        user = await UserRepository(session).get_by_telegram_id(777)
        assert user is not None
        assert user.download_count == 1

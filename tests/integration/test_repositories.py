"""Integration tests for SQLAlchemy repositories and user data isolation."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.database.repositories.download_repository import DownloadRepository
from app.database.repositories.media_repository import MediaRepository
from app.database.repositories.provider_repository import ProviderRepository
from app.database.repositories.search_repository import SearchRepository
from app.database.repositories.user_repository import UserRepository
from app.database.session import DatabaseManager


@pytest.mark.asyncio
async def test_repositories_and_user_download_isolation(db_manager: DatabaseManager) -> None:
    async with db_manager.session() as session:
        user_repo = UserRepository(session)
        media_repo = MediaRepository(session)
        search_repo = SearchRepository(session)
        prov_repo = ProviderRepository(session)
        dl_repo = DownloadRepository(session)

        u1 = await user_repo.get_or_create(1001, username="alice")
        u2 = await user_repo.get_or_create(1002, username="bob")

        media = await media_repo.upsert_media(
            title="Interstellar",
            media_type="movie",
            release_year=2014,
            imdb_id="tt0816692",
        )
        prov = await prov_repo.get_or_create("opensubtitles", priority=10)
        search = await search_repo.create_search(
            user_id=u1.id,
            media_id=media.id,
            raw_query="Interstellar 2014",
            normalized_query="Interstellar",
            parsed_metadata={"year": 2014},
            selected_language="fa",
            results_count=1,
            cache_hit=False,
            latency_ms=120,
            status="success",
        )
        assert search.id > 0

        d1 = await dl_repo.create_download(
            user_id=u1.id,
            subtitle_result_id=None,
            provider_name=prov.name,
            provider_file_id="99",
            language="fa",
            file_name="Interstellar.fa.srt",
            file_format="srt",
            file_size_bytes=1234,
        )

        # User 2 must NOT be able to read User 1's download record
        assert await dl_repo.get_user_download_by_id(download_id=d1.id, user_id=u2.id) is None
        assert await dl_repo.get_user_download_by_id(download_id=d1.id, user_id=u1.id) is not None

        await prov_repo.record_usage(
            provider_name="opensubtitles",
            usage_date=datetime.now(UTC).date(),
            search_requests=1,
            download_requests=1,
            latency_ms=120,
            quota_remaining=19,
        )
        usage_rows = await prov_repo.get_usage_for_date(datetime.now(UTC).date())
        assert len(usage_rows) == 1
        assert usage_rows[0][1].quota_remaining == 19

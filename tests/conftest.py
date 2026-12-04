"""Shared pytest fixtures for unit and integration tests."""

from __future__ import annotations

import pytest
import pytest_asyncio
from app.core.cache import CacheManager
from app.core.config import Settings
from app.database.base import Base
from app.database.session import DatabaseManager
from fakeredis.aioredis import FakeRedis
from pydantic import SecretStr


@pytest.fixture
def test_settings(tmp_path) -> Settings:
    return Settings(
        bot_token=SecretStr("123456:TEST_TOKEN_FOR_UNIT_TESTS_ONLY"),
        admin_ids=[999999],
        environment="test",
        database_url="sqlite+aiosqlite:///:memory:",
        redis_url="redis://localhost:6379/0",
        opensubtitles_enabled=True,
        opensubtitles_api_key=SecretStr("os-test-api-key"),
        opensubtitles_username="testuser",
        opensubtitles_password=SecretStr("testpass"),
        subdl_enabled=True,
        subdl_api_key=SecretStr("subdl-test-api-key"),
        tmdb_enabled=False,
        provider_max_retries=1,
        provider_retry_base_delay=0.01,
        provider_circuit_failure_threshold=3,
        provider_circuit_recovery_seconds=10,
        temp_dir=tmp_path / "sub_tmp",
        max_download_size_bytes=1024 * 1024,
        max_extracted_archive_size_bytes=2 * 1024 * 1024,
        results_per_page=3,
    )


@pytest_asyncio.fixture
async def fake_redis() -> FakeRedis:
    client = FakeRedis(decode_responses=False)
    yield client
    await client.aclose()


@pytest_asyncio.fixture
async def cache_manager(fake_redis: FakeRedis) -> CacheManager:
    return CacheManager(fake_redis)


@pytest_asyncio.fixture
async def db_manager(test_settings: Settings) -> DatabaseManager:
    db = DatabaseManager(test_settings)
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield db
    await db.dispose()

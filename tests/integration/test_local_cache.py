"""Verify cPanel storage and rate limits work without a Redis server."""

import asyncio
from types import SimpleNamespace

import pytest
from app.core.config import Settings
from app.core.exceptions import RateLimitExceededError
from app.core.local_cache import LocalCacheManager
from app.database.session import DatabaseManager
from app.main import build_container


async def test_cpanel_cache_survives_restart_and_shares_counters(
    test_settings: Settings,
    db_manager: DatabaseManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.core.rate_limit.time", SimpleNamespace(time=lambda: 120))
    settings = test_settings.model_copy(
        update={"cpanel_mode": True, "cpanel_data_dir": test_settings.temp_dir}
    )
    first = build_container(settings, db=db_manager)
    ticket = {"title": "Dune"}
    assert await first.cache.set_json("inline_search", "ticket", ticket, ttl_seconds=60)
    assert await first.cache.set_bytes("subtitle_file", "file", b"subtitle", ttl_seconds=60)
    await first.rate_limiter.enforce_user_search(123, 1)

    restarted = build_container(settings, db=db_manager)
    assert await restarted.cache.ping()
    assert await restarted.cache.get_json("inline_search", "ticket") == ticket
    assert await restarted.cache.get_bytes("subtitle_file", "file") == b"subtitle"
    with pytest.raises(RateLimitExceededError):
        await restarted.rate_limiter.enforce_user_search(123, 1)

    alternate = LocalCacheManager(settings.cpanel_data_dir / "cache")
    values = await asyncio.gather(
        *(cache.increment_counter("test", "atomic") for cache in [first.cache, alternate] * 4)
    )
    assert sorted(values) == list(range(1, 9))

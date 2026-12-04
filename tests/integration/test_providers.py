"""Integration tests for OpenSubtitles and SubDL provider adapters using mocked HTTP."""

from __future__ import annotations

import io
import time
import zipfile

import httpx
import jwt
import pytest
from app.core.config import Settings
from app.core.exceptions import (
    FileTooLargeError,
    ProviderCircuitOpenError,
    ProviderError,
    ProviderQuotaExceededError,
    SSRFError,
)
from app.providers.opensubtitles import OpenSubtitlesProvider
from app.providers.registry import ProviderRegistry
from app.providers.subdl import SubDLProvider
from app.schemas.media import MediaType
from app.schemas.subtitle import SubtitleResult, SubtitleSearchQuery
from app.services.download_service import DownloadService


async def test_subdl_download_redirects_validate_destination_and_drop_credentials(
    test_settings: Settings,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "api.subdl.com":
            return httpx.Response(302, headers={"Location": "https://dl.subdl.com/file"})
        return httpx.Response(302, headers={"Location": "https://example.com/file"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        provider = SubDLProvider(test_settings, http_client=client)
        with pytest.raises(SSRFError):
            await provider._stream_download(
                client, "https://api.subdl.com/file", provider._headers()
            )

    assert [request.url.host for request in requests] == ["api.subdl.com", "dl.subdl.com"]
    assert "Authorization" in requests[0].headers
    assert "Authorization" not in requests[1].headers


@pytest.mark.asyncio
async def test_opensubtitles_login_search_download_and_health(test_settings: Settings) -> None:
    sample_jwt = jwt.encode(
        {"iss": "test", "exp": int(time.time()) + 3600},
        "secret",
        algorithm="HS256",
    )
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.host}{request.url.path}")
        if request.url.host in {"api.opensubtitles.com", "vip-api.opensubtitles.com"}:
            assert request.headers.get("Api-Key") == "os-test-api-key"
            assert "User-Agent" in request.headers
        else:
            # Never leak Api-Key to temporary file download host
            assert "Api-Key" not in request.headers

        if request.url.path.endswith("/login"):
            return httpx.Response(
                200,
                json={
                    "user": {"allowed_downloads": 100},
                    "base_url": "vip-api.opensubtitles.com",
                    "token": sample_jwt,
                    "status": 200,
                },
            )
        if request.url.path.endswith("/subtitles"):
            assert request.url.host == "vip-api.opensubtitles.com"
            assert request.headers.get("Authorization") == f"Bearer {sample_jwt}"
            # Verify sorted params & parent_imdb_id for TV episode
            assert request.url.params.get("parent_imdb_id") == "903747"
            assert request.url.params.get("season_number") == "2"
            assert request.url.params.get("episode_number") == "3"
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "data": [
                        {
                            "id": "555",
                            "type": "subtitle",
                            "attributes": {
                                "subtitle_id": "555",
                                "language": "fa",
                                "download_count": 40,
                                "fps": 23.976,
                                "hd": True,
                                "from_trusted": True,
                                "release": "Breaking.Bad.S02E03.1080p.BluRay.x264-DEMAND",
                                "feature_details": {
                                    "parent_title": "Breaking Bad",
                                    "parent_imdb_id": 903747,
                                    "season_number": 2,
                                    "episode_number": 3,
                                    "year": 2009,
                                },
                                "files": [
                                    {
                                        "file_id": 98765,
                                        "file_name": "Breaking.Bad.S02E03.fa.srt",
                                    }
                                ],
                            },
                        }
                    ],
                },
            )
        if request.url.path.endswith("/download"):
            return httpx.Response(
                200,
                json={
                    "link": "https://www.opensubtitles.com/download/temp123/sub.srt",
                    "file_name": "Breaking.Bad.S02E03.fa.srt",
                    "requests": 1,
                    "remaining": 99,
                },
            )
        if request.url.host == "www.opensubtitles.com":
            return httpx.Response(
                200,
                content="1\n00:00:01,000 --> 00:00:03,000\nبریکینگ بد\n".encode(),
            )
        if request.url.path.endswith("/infos/formats"):
            return httpx.Response(200, json={"data": {"output_formats": ["srt", "vtt"]}})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenSubtitlesProvider(test_settings, http_client=client)
    try:
        health = await provider.health_check()
        assert health.healthy is True

        results = await provider.search(
            SubtitleSearchQuery(
                query="Breaking Bad",
                languages=["fa", "en"],
                media_type=MediaType.TV,
                imdb_id="tt0903747",
                season=2,
                episode=3,
            )
        )
        assert len(results) == 1
        assert results[0].language == "fa"
        assert results[0].provider_file_id == "98765"
        assert results[0].fps == 23.976
        assert results[0].resolution == "1080p"

        dl = await provider.download(results[0])
        assert dl.provider == "opensubtitles"
        assert "بریکینگ بد".encode() in dl.content
        assert provider.last_quota_remaining == 99
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_opensubtitles_quota_exceeded_error(test_settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/login"):
            return httpx.Response(200, json={"token": "tok", "base_url": "api.opensubtitles.com"})
        if request.url.path.endswith("/download"):
            return httpx.Response(
                406,
                json={"message": "You have downloaded your allowed 20 subtitles for 24h."},
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenSubtitlesProvider(test_settings, http_client=client)
    try:
        from app.schemas.subtitle import SubtitleResult

        res = SubtitleResult(
            provider="opensubtitles",
            provider_file_id="123",
            title="Test",
            language="en",
            release_name="Test.2020",
        )
        with pytest.raises(ProviderQuotaExceededError):
            await provider.download(res)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_subdl_v2_search_download_and_health(test_settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer subdl-test-api-key"
        if request.url.path == "/api/v2/me":
            return httpx.Response(
                200,
                json={
                    "plan": {"is_pro": False, "name": "Free"},
                    "usage": {"search": {"used": 10, "limit": 2000, "remaining": 1990}},
                },
            )
        if request.url.path == "/api/v2/subtitles/search":
            return httpx.Response(
                200,
                headers={"X-RateLimit-Remaining": "1989", "X-RateLimit-Limit": "2000"},
                json={
                    "status": True,
                    "results": [
                        {
                            "sd_id": "sd123",
                            "type": "movie",
                            "name": "Interstellar",
                            "year": 2014,
                            "imdb_id": "tt0816692",
                        }
                    ],
                    "subtitles": [
                        {
                            "n_id": "n_fa_1",
                            "release_name": "Interstellar.2014.1080p.BluRay.x264-SPARKS",
                            "lang": "FA",
                            "url": "/subtitle/3197651-3213944.zip",
                            "unpack_files": [
                                {
                                    "file_n_id": "fn1",
                                    "name": "Interstellar.2014.1080p.srt",
                                    "url": "https://dl.subdl.com/subtitle/3197651/Interstellar.srt",
                                }
                            ],
                        }
                    ],
                },
            )
        if request.url.path == "/api/v2/subtitles/n_fa_1/download":
            assert request.url.params.get("format") == "file"
            return httpx.Response(
                200,
                headers={"Content-Disposition": 'attachment; filename="Interstellar.fa.srt"'},
                content="1\n00:00:01,000 --> 00:00:04,000\nمیان‌ستاره‌ای\n".encode(),
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = SubDLProvider(test_settings, http_client=client)
    try:
        health = await provider.health_check()
        assert health.healthy is True
        assert health.quota_remaining == 1990

        results = await provider.search(
            SubtitleSearchQuery(
                query="Interstellar",
                languages=["fa", "en"],
                media_type=MediaType.MOVIE,
                imdb_id="tt0816692",
            )
        )
        assert len(results) == 1
        assert results[0].language == "fa"
        assert results[0].resolution == "1080p"

        dl = await provider.download(results[0])
        assert dl.file_name == "Interstellar.fa.srt"
        assert "میان‌ستاره‌ای".encode() in dl.content
    finally:
        await client.aclose()


async def test_subdl_downloads_matching_unpack_file_or_whole_season(
    test_settings: Settings,
) -> None:
    episode_file = b"1\n00:00:01,000 --> 00:00:03,000\nEpisode two\n"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as pack:
        pack.writestr("Show.S01E01.srt", b"1\n00:00:01,000 --> 00:00:03,000\nEpisode one\n")
        pack.writestr("Show.S01E02.srt", episode_file)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            episode = request.url.params.get("episode")
            if not episode:
                assert request.url.params["full_season"] == "1"
            files = [
                {
                    "name": "02 The second episode.srt",
                    "season": 0,
                    "episode": 2,
                    "url": "https://dl.subdl.com/episode-two.srt",
                }
            ]
            return httpx.Response(
                200,
                json={
                    "subtitles": [
                        {
                            "n_id": "season_pack",
                            "lang": "EN",
                            "name": "Show S01",
                            "full_season": True,
                            "url": "/subtitle/season_pack.zip",
                            "unpack_files": files,
                        }
                    ]
                },
            )
        if request.url.host == "dl.subdl.com":
            assert request.url.path == "/episode-two.srt"
            assert "Authorization" not in request.headers
            return httpx.Response(200, content=episode_file)
        assert request.url.params["format"] == "zip"
        return httpx.Response(200, content=archive.getvalue())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SubDLProvider(test_settings, http_client=client)
        service = DownloadService(test_settings, ProviderRegistry([provider]))
        season_query = SubtitleSearchQuery(
            query="Show",
            media_type=MediaType.TV,
            season=1,
            imdb_id="tt4574334",
        )
        (episode_result,) = await provider.search(season_query.model_copy(update={"episode": 2}))
        episode = await service.download_and_validate(
            episode_result,
            telegram_user_id=777,
            season=1,
            episode=2,
        )
        assert episode.content == episode_file
        assert episode.file_format == "srt"

        (pack_result,) = await provider.search(season_query)
        pack_download = await service.download_and_validate(
            pack_result, telegram_user_id=777, season=1
        )
        assert pack_download.file_format == "zip"
        assert pack_download.content == archive.getvalue()


async def test_subdl_retries_zip_when_single_file_download_returns_conflict(
    test_settings: Settings,
) -> None:
    formats = []
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as pack:
        pack.writestr("Show.S01E01.srt", b"1\n00:00:01,000 --> 00:00:03,000\nWrong episode\n")
        pack.writestr("Show.S01E02.srt", b"1\n00:00:01,000 --> 00:00:03,000\nRight episode\n")

    def handler(request: httpx.Request) -> httpx.Response:
        fmt = request.url.params["format"]
        formats.append(fmt)
        if fmt == "file":
            return httpx.Response(409, json={"error": "not_a_single_file"})
        return httpx.Response(200, content=archive.getvalue())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SubDLProvider(test_settings, http_client=client)
        service = DownloadService(test_settings, ProviderRegistry([provider]))
        result = SubtitleResult(
            provider="subdl",
            provider_file_id="legacy",
            title="Show",
            language="en",
            release_name="Show.S01E02",
            metadata={"n_id": "legacy", "unpack_count": 1},
        )
        download = await service.download_and_validate(
            result,
            telegram_user_id=777,
            season=1,
            episode=2,
        )
    assert formats == ["file", "zip"]
    assert download.extracted_from_archive
    assert b"Right episode" in download.content


@pytest.mark.asyncio
async def test_circuit_breaker_opens_and_rejects_excessive_failures(
    test_settings: Settings,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "Upstream down"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = SubDLProvider(test_settings, http_client=client)
    try:
        q = SubtitleSearchQuery(query="Inception", languages=["en"])
        for _ in range(test_settings.provider_circuit_failure_threshold):
            with pytest.raises(ProviderError):
                await provider.search(q)

        with pytest.raises(ProviderCircuitOpenError):
            await provider.search(q)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_oversized_download_rejected(test_settings: Settings) -> None:
    small_settings = test_settings.model_copy(update={"max_download_size_bytes": 64})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"1\n00:00:01,000 --> 00:00:02,000\n" + b"A" * 500)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = SubDLProvider(small_settings, http_client=client)
    try:
        from app.schemas.subtitle import SubtitleResult

        res = SubtitleResult(
            provider="subdl",
            provider_file_id="n1",
            title="Big",
            language="en",
            release_name="Big.2020",
            metadata={"n_id": "n1"},
        )
        with pytest.raises(FileTooLargeError):
            await provider.download(res)
    finally:
        await client.aclose()

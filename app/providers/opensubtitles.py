"""Official OpenSubtitles REST API v1 provider adapter.

API reference: https://opensubtitles.stoplight.io/docs/opensubtitles-api
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

import httpx
import jwt

from app.core.config import Settings
from app.core.exceptions import (
    FileTooLargeError,
    ProviderAuthError,
    ProviderError,
    ProviderQuotaExceededError,
    ProviderRateLimitError,
)
from app.core.logging import get_logger
from app.core.security import sanitize_filename, validate_download_url
from app.providers.base import BaseProvider, extract_release_attributes
from app.schemas.media import MediaType
from app.schemas.subtitle import (
    DownloadedSubtitle,
    ProviderHealthStatus,
    SubtitleResult,
    SubtitleSearchQuery,
)
from app.utils.language import normalize_language, to_opensubtitles_languages

logger = get_logger(__name__)

OPENSUBTITLES_ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "opensubtitles.com",
        "opensubtitles.org",
    }
)


def _normalize_imdb_int(imdb_id: str | None) -> int | None:
    """Convert 'tt0816692' or '816692' into OpenSubtitles integer IMDb ID."""
    if not imdb_id:
        return None
    digits = imdb_id.strip().lower().removeprefix("tt").lstrip("0")
    if digits.isdigit():
        return int(digits)
    return None


class OpenSubtitlesProvider(BaseProvider):
    """Adapter for the official OpenSubtitles REST API v1."""

    name = "opensubtitles"
    reliability_score = 0.92

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            enabled=settings.opensubtitles_enabled,
            timeout_seconds=settings.opensubtitles_timeout_seconds,
            max_concurrency=settings.opensubtitles_max_concurrency,
            max_retries=settings.provider_max_retries,
            retry_base_delay=settings.provider_retry_base_delay,
            circuit_failure_threshold=settings.provider_circuit_failure_threshold,
            circuit_recovery_seconds=settings.provider_circuit_recovery_seconds,
            http_client=http_client,
        )
        self._api_key = settings.opensubtitles_api_key.get_secret_value().strip()
        self._user_agent = settings.opensubtitles_user_agent.strip() or "SubtitleAggregatorBot v1.0"
        self._username = settings.opensubtitles_username.strip()
        self._password = settings.opensubtitles_password.get_secret_value()
        self._default_base_url = settings.opensubtitles_base_url.rstrip("/")
        self._active_base_url = self._default_base_url
        self._max_download_size_bytes = settings.max_download_size_bytes
        self.last_quota_limit = settings.opensubtitles_daily_download_limit

        self._jwt_token: str | None = None
        self._jwt_expires_at: float = 0.0
        self._auth_lock = asyncio.Lock()
        self._login_permanently_failed = False

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key)

    def _base_headers(self, *, include_auth: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Api-Key": self._api_key,
            "User-Agent": self._user_agent,
        }
        if include_auth and self._jwt_token:
            headers["Authorization"] = f"Bearer {self._jwt_token}"
        return headers

    def _token_is_valid(self) -> bool:
        if not self._jwt_token:
            return False
        # Refresh 5 minutes before actual expiration
        return time.time() < (self._jwt_expires_at - 300)

    def _extract_jwt_exp(self, token: str) -> float:
        try:
            claims = jwt.decode(token, options={"verify_signature": False})
            exp = claims.get("exp")
            if isinstance(exp, (int, float)):
                return float(exp)
        except Exception as exc:
            logger.debug("Could not decode JWT exp claim; using default 23h TTL: %s", exc)
        # OpenSubtitles tokens are valid 24h by specification
        return time.time() + 23 * 3600

    async def _ensure_authenticated(self, *, force_refresh: bool = False) -> None:
        """Authenticate with OpenSubtitles /login when username/password are configured."""
        if not self._username or not self._password:
            return
        if self._login_permanently_failed:
            return
        if not force_refresh and self._token_is_valid():
            return

        async with self._auth_lock:
            if not force_refresh and self._token_is_valid():
                return
            client = self._get_client()
            resp = await client.post(
                f"{self._default_base_url}/login",
                headers=self._base_headers(include_auth=False),
                json={"username": self._username, "password": self._password},
            )
            if resp.status_code == 401:
                self._login_permanently_failed = True
                raise ProviderAuthError(
                    self.name, "Invalid OpenSubtitles username or password (401)"
                )
            if resp.status_code == 403:
                raise ProviderAuthError(self.name, "OpenSubtitles API key or User-Agent rejected")
            if resp.status_code == 429:
                raise ProviderRateLimitError(self.name, message="Login rate limit reached")
            if resp.status_code >= 500:
                raise ProviderError(
                    f"OpenSubtitles login server error {resp.status_code}",
                    provider_name=self.name,
                    status_code=resp.status_code,
                    retryable=True,
                )
            if resp.status_code >= 400:
                raise ProviderError(
                    f"OpenSubtitles login failed with status {resp.status_code}",
                    provider_name=self.name,
                    status_code=resp.status_code,
                    retryable=False,
                )

            payload = resp.json()
            token = payload.get("token")
            if not token:
                raise ProviderAuthError(self.name, "Login response missing JWT token")
            self._jwt_token = str(token)
            self._jwt_expires_at = self._extract_jwt_exp(self._jwt_token)
            returned_host = payload.get("base_url")
            if isinstance(returned_host, str) and returned_host.strip():
                host = returned_host.strip().removeprefix("https://").removeprefix("http://")
                if host in {"api.opensubtitles.com", "vip-api.opensubtitles.com"}:
                    self._active_base_url = f"https://{host}/api/v1"
            user_info = payload.get("user") or {}
            if isinstance(user_info.get("allowed_downloads"), (int, float)):
                self.last_quota_limit = int(user_info["allowed_downloads"])

    def _raise_for_http_error(self, resp: httpx.Response) -> None:
        status = resp.status_code
        body_msg = ""
        try:
            data = resp.json()
            if isinstance(data, dict):
                body_msg = str(data.get("message") or data.get("error") or "")
        except Exception:
            body_msg = resp.text[:200]

        if status == 401:
            raise ProviderAuthError(self.name, body_msg or "Unauthorized")
        if status == 403:
            raise ProviderAuthError(
                self.name, body_msg or "Forbidden (check API key and User-Agent)"
            )
        if status == 406:
            if "invalid token" in body_msg.lower():
                self._jwt_token = None
                self._jwt_expires_at = 0.0
                raise ProviderError(
                    "OpenSubtitles JWT token expired or invalid",
                    provider_name=self.name,
                    status_code=406,
                    retryable=True,
                )
            if "quota" in body_msg.lower() or "allowed" in body_msg.lower():
                raise ProviderQuotaExceededError(self.name, body_msg or "Download quota exceeded")
            raise ProviderError(
                f"OpenSubtitles 406 Not Acceptable: {body_msg}",
                provider_name=self.name,
                status_code=406,
                retryable=False,
            )
        if status == 410:
            raise ProviderError(
                "OpenSubtitles temporary download link expired (410)",
                provider_name=self.name,
                status_code=410,
                retryable=False,
            )
        if status == 429:
            retry_after_raw = resp.headers.get("Retry-After")
            retry_after = (
                float(retry_after_raw) if retry_after_raw and retry_after_raw.isdigit() else None
            )
            raise ProviderRateLimitError(self.name, retry_after=retry_after, message=body_msg)
        if status >= 500:
            raise ProviderError(
                f"OpenSubtitles server error {status}: {body_msg}",
                provider_name=self.name,
                status_code=status,
                retryable=True,
            )
        if status >= 400:
            raise ProviderError(
                f"OpenSubtitles request error {status}: {body_msg}",
                provider_name=self.name,
                status_code=status,
                retryable=False,
            )

    def _build_search_params(
        self, query: SubtitleSearchQuery
    ) -> list[tuple[str, str | int | float | bool | None]]:
        """Build sorted, lowercase, non-empty OpenSubtitles query params."""
        params: dict[str, str | int | float | bool | None] = {
            "languages": to_opensubtitles_languages(query.languages),
        }

        imdb_num = _normalize_imdb_int(query.imdb_id)
        if query.media_type == MediaType.TV:
            if imdb_num is not None:
                params["parent_imdb_id"] = str(imdb_num)
            elif query.tmdb_id is not None:
                params["parent_tmdb_id"] = str(query.tmdb_id)
            if query.season is not None:
                params["season_number"] = str(query.season)
            if query.episode is not None:
                params["episode_number"] = str(query.episode)
            params["type"] = "episode"
        elif query.media_type == MediaType.MOVIE:
            if imdb_num is not None:
                params["imdb_id"] = str(imdb_num)
            elif query.tmdb_id is not None:
                params["tmdb_id"] = str(query.tmdb_id)
            params["type"] = "movie"
        else:
            if imdb_num is not None:
                params["imdb_id"] = str(imdb_num)
            elif query.tmdb_id is not None:
                params["tmdb_id"] = str(query.tmdb_id)

        if query.release_year is not None and imdb_num is None and query.tmdb_id is None:
            params["year"] = str(query.release_year)

        if query.file_hash and len(query.file_hash) == 16:
            params["moviehash"] = query.file_hash.lower()

        text_query = (query.release_name or query.query or "").strip().lower()
        if text_query and (imdb_num is None and query.tmdb_id is None or query.file_hash):
            params["query"] = text_query

        # OpenSubtitles recommends sorted params to maximize CDN cache hits and avoid redirects
        return sorted(params.items(), key=lambda kv: kv[0])

    async def search(self, query: SubtitleSearchQuery) -> list[SubtitleResult]:
        async def _do_search() -> list[SubtitleResult]:
            await self._ensure_authenticated()
            client = self._get_client()
            params = self._build_search_params(query)
            resp = await client.get(
                f"{self._active_base_url}/subtitles",
                headers=self._base_headers(include_auth=bool(self._jwt_token)),
                params=params,
            )
            if resp.status_code >= 400:
                self._raise_for_http_error(resp)
            payload = resp.json()
            return self._parse_search_response(payload, query)

        return await self.execute_with_resilience("search", _do_search)

    def _parse_search_response(
        self, payload: dict[str, Any], query: SubtitleSearchQuery
    ) -> list[SubtitleResult]:
        results: list[SubtitleResult] = []
        items = payload.get("data") or []
        if not isinstance(items, list):
            return results

        allowed_langs = {lang for raw in query.languages if (lang := normalize_language(raw))}

        for item in items:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes") or {}
            if not isinstance(attrs, dict):
                continue

            lang_code = normalize_language(attrs.get("language"))
            if not lang_code or (allowed_langs and lang_code not in allowed_langs):
                continue

            files = attrs.get("files") or []
            if not isinstance(files, list) or not files:
                continue
            first_file = files[0] if isinstance(files[0], dict) else {}
            file_id = first_file.get("file_id")
            if file_id is None:
                continue

            release_name = str(
                attrs.get("release") or first_file.get("file_name") or query.query
            ).strip()
            file_name = str(first_file.get("file_name") or f"{release_name}.srt")
            ext = "srt"
            if "." in file_name:
                cand_ext = file_name.rsplit(".", 1)[-1].lower()
                if cand_ext in {"srt", "ass", "ssa", "vtt"}:
                    ext = cand_ext

            feature = attrs.get("feature_details") or {}
            title = str(
                feature.get("movie_name")
                or feature.get("title")
                or feature.get("parent_title")
                or query.query
            )
            media_imdb = feature.get("parent_imdb_id") or feature.get("imdb_id")
            media_id = f"tt{media_imdb}" if media_imdb else None

            fps_val = attrs.get("fps")
            fps: float | None = (
                float(fps_val) if isinstance(fps_val, (int, float)) and fps_val > 0 else None
            )

            rating_val = attrs.get("ratings")
            rating: float | None = (
                float(rating_val)
                if isinstance(rating_val, (int, float)) and rating_val > 0
                else None
            )

            upload_dt: datetime | None = None
            raw_date = attrs.get("upload_date")
            if isinstance(raw_date, str) and raw_date:
                try:
                    upload_dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                    if upload_dt.tzinfo is None:
                        upload_dt = upload_dt.replace(tzinfo=UTC)
                except ValueError:
                    upload_dt = None

            parsed_attrs = extract_release_attributes(release_name)
            resolution = parsed_attrs["resolution"]
            if resolution is None and attrs.get("hd") is True:
                resolution = "hd"

            results.append(
                SubtitleResult(
                    provider=self.name,
                    provider_file_id=str(file_id),
                    media_id=media_id,
                    title=title,
                    language=lang_code,
                    release_name=release_name,
                    file_format=ext,
                    fps=fps,
                    resolution=resolution,
                    source_type=parsed_attrs["source_type"],
                    codec=parsed_attrs["codec"],
                    release_group=parsed_attrs["release_group"],
                    downloads=int(attrs.get("download_count") or 0),
                    rating=rating,
                    upload_date=upload_dt,
                    download_url=None,  # Resolved dynamically on download via POST /download
                    provenance=[self.name],
                    # OpenSubtitles download URLs expire <3h and should not be cached;
                    # downloaded subtitle bytes can only be cached transiently per terms.
                    cacheable_file=False,
                    metadata={
                        "subtitle_id": attrs.get("subtitle_id"),
                        "file_name": file_name,
                        "hearing_impaired": bool(attrs.get("hearing_impaired", False)),
                        "hd": bool(attrs.get("hd", False)),
                        "from_trusted": bool(attrs.get("from_trusted", False)),
                        "ai_translated": bool(attrs.get("ai_translated", False)),
                        "machine_translated": bool(attrs.get("machine_translated", False)),
                        "moviehash_match": bool(attrs.get("moviehash_match", False)),
                        "season_number": feature.get("season_number"),
                        "episode_number": feature.get("episode_number"),
                        "year": feature.get("year"),
                    },
                )
            )
        return results

    async def download(self, result: SubtitleResult) -> DownloadedSubtitle:
        async def _do_download() -> DownloadedSubtitle:
            await self._ensure_authenticated()
            client = self._get_client()

            try:
                file_id_int = int(result.provider_file_id)
            except ValueError as exc:
                raise ProviderError(
                    f"Invalid OpenSubtitles file_id '{result.provider_file_id}'",
                    provider_name=self.name,
                    retryable=False,
                ) from exc

            resp = await client.post(
                f"{self._active_base_url}/download",
                headers=self._base_headers(include_auth=bool(self._jwt_token)),
                json={"file_id": file_id_int},
            )
            if resp.status_code >= 400:
                self._raise_for_http_error(resp)

            data = resp.json()
            if isinstance(data.get("remaining"), (int, float)):
                self.last_quota_remaining = int(data["remaining"])

            raw_link = data.get("link")
            if not isinstance(raw_link, str) or not raw_link:
                raise ProviderError(
                    "OpenSubtitles /download response missing temporary link",
                    provider_name=self.name,
                    retryable=False,
                )

            safe_link = validate_download_url(
                raw_link,
                allowed_hosts=OPENSUBTITLES_ALLOWED_DOWNLOAD_HOSTS,
                require_https=True,
            )

            # Stream file download with strict byte limit
            content = await self._stream_download(client, safe_link)
            remote_name = str(
                data.get("file_name")
                or result.metadata.get("file_name")
                or f"{result.release_name}.{result.file_format}"
            )
            safe_name = sanitize_filename(
                remote_name,
                fallback_stem=f"{result.title}_{result.language}",
                default_extension=f".{result.file_format}",
            )
            ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else result.file_format
            return DownloadedSubtitle(
                provider=self.name,
                provider_file_id=result.provider_file_id,
                language=result.language,
                file_name=safe_name,
                file_format=ext,
                content=content,
                file_size_bytes=len(content),
                attribution_note="Source: OpenSubtitles.com",
            )

        return await self.execute_with_resilience("download", _do_download)

    async def _stream_download(self, client: httpx.AsyncClient, url: str) -> bytes:
        chunks: list[bytes] = []
        total = 0
        async with self._open_download_stream(
            client, url, allowed_hosts=OPENSUBTITLES_ALLOWED_DOWNLOAD_HOSTS
        ) as resp:
            if resp.status_code >= 400:
                await resp.aread()
                self._raise_for_http_error(resp)
            content_length = resp.headers.get("Content-Length")
            if (
                content_length
                and content_length.isdigit()
                and int(content_length) > self._max_download_size_bytes
            ):
                raise FileTooLargeError(
                    f"File size {content_length} exceeds limit {self._max_download_size_bytes}",
                    user_message="The subtitle file exceeds the maximum allowed size.",
                )
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                total += len(chunk)
                if total > self._max_download_size_bytes:
                    raise FileTooLargeError(
                        f"Downloaded bytes exceeded limit {self._max_download_size_bytes}",
                        user_message="The subtitle file exceeds the maximum allowed size.",
                    )
                chunks.append(chunk)
        return b"".join(chunks)

    async def health_check(self) -> ProviderHealthStatus:
        if not self.enabled or not self.is_configured:
            return self.build_health_snapshot(
                healthy=False,
                error="Disabled or missing OPENSUBTITLES_API_KEY",
            )

        start = time.monotonic()
        try:
            client = self._get_client()
            async with asyncio.timeout(self.timeout_seconds):
                resp = await client.get(
                    f"{self._active_base_url}/infos/formats",
                    headers=self._base_headers(include_auth=False),
                )
            latency_ms = int((time.monotonic() - start) * 1000)
            if resp.status_code >= 400:
                self._raise_for_http_error(resp)
            return self.build_health_snapshot(healthy=True, latency_ms=latency_ms)
        except Exception as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            return self.build_health_snapshot(
                healthy=False,
                latency_ms=latency_ms,
                error=str(exc),
            )

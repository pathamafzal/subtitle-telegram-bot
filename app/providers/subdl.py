"""Official SubDL API v2 provider adapter.

API reference: https://subdl.com/developers
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx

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
from app.schemas.media import MediaCandidate, MediaType, ParsedQuery
from app.schemas.subtitle import (
    DownloadedSubtitle,
    ProviderHealthStatus,
    SubtitleResult,
    SubtitleSearchQuery,
)
from app.utils.archive import episode_tags
from app.utils.language import normalize_language, to_subdl_languages

logger = get_logger(__name__)

SUBDL_ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "api.subdl.com",
        "dl.subdl.com",
        "subdl.com",
    }
)


def _format_imdb_id(imdb_id: str | None) -> str | None:
    if not imdb_id:
        return None
    cleaned = imdb_id.strip().lower()
    if cleaned.startswith("tt") and cleaned[2:].isdigit():
        return cleaned
    if cleaned.isdigit():
        return f"tt{cleaned}"
    return None


class SubDLProvider(BaseProvider):
    """Adapter for the official SubDL API v2."""

    name = "subdl"
    reliability_score = 0.88

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            enabled=settings.subdl_enabled,
            timeout_seconds=settings.subdl_timeout_seconds,
            max_concurrency=settings.subdl_max_concurrency,
            max_retries=settings.provider_max_retries,
            retry_base_delay=settings.provider_retry_base_delay,
            circuit_failure_threshold=settings.provider_circuit_failure_threshold,
            circuit_recovery_seconds=settings.provider_circuit_recovery_seconds,
            http_client=http_client,
        )
        self._api_key = settings.subdl_api_key.get_secret_value().strip()
        self._base_url = settings.subdl_base_url.rstrip("/")
        self._download_base_url = settings.subdl_download_base_url.rstrip("/")
        self._max_download_size_bytes = settings.max_download_size_bytes
        self.last_quota_limit = settings.subdl_daily_search_limit

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key)

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._api_key}",
        }

    def _update_rate_headers(self, resp: httpx.Response) -> None:
        rem = resp.headers.get("X-RateLimit-Remaining")
        lim = resp.headers.get("X-RateLimit-Limit")
        if rem and rem.isdigit():
            self.last_quota_remaining = int(rem)
        if lim and lim.isdigit():
            self.last_quota_limit = int(lim)

    def _raise_for_http_error(self, resp: httpx.Response) -> None:
        status = resp.status_code
        err_code = ""
        err_msg = ""
        try:
            payload = resp.json()
            if isinstance(payload, dict):
                err_obj = payload.get("error")
                if isinstance(err_obj, dict):
                    err_code = str(err_obj.get("code") or "")
                    err_msg = str(err_obj.get("message") or "")
                elif isinstance(err_obj, str):
                    err_msg = err_obj
                elif payload.get("message"):
                    err_msg = str(payload["message"])
        except Exception:
            err_msg = resp.text[:200]

        if status == 401:
            raise ProviderAuthError(self.name, err_msg or "Invalid SubDL API key")
        if status == 403:
            raise ProviderAuthError(self.name, err_msg or "SubDL API access forbidden")
        if status == 402:
            raise ProviderQuotaExceededError(self.name, err_msg or "SubDL paid plan required")
        if status == 429 or err_code == "quota_exceeded":
            if err_code == "quota_exceeded":
                raise ProviderQuotaExceededError(self.name, err_msg or "SubDL quota exceeded")
            reset_raw = resp.headers.get("X-RateLimit-Reset")
            retry_after = float(reset_raw) if reset_raw and reset_raw.isdigit() else None
            raise ProviderRateLimitError(self.name, retry_after=retry_after, message=err_msg)
        if status >= 500:
            raise ProviderError(
                f"SubDL server error {status}: {err_msg}",
                provider_name=self.name,
                status_code=status,
                retryable=True,
            )
        if status >= 400:
            raise ProviderError(
                f"SubDL request error {status}: {err_msg}",
                provider_name=self.name,
                status_code=status,
                retryable=False,
            )

    async def search(self, query: SubtitleSearchQuery) -> list[SubtitleResult]:
        async def _do_search() -> list[SubtitleResult]:
            client = self._get_client()
            languages_param = to_subdl_languages(query.languages)
            imdb_str = _format_imdb_id(query.imdb_id)
            whole_season = (
                query.media_type == MediaType.TV
                and query.season is not None
                and query.episode is None
            )

            # 1) If release filename was given without external IDs, try /api/v2/files/search
            if query.release_name and not (
                imdb_str or query.tmdb_id or query.subdl_id or whole_season
            ):
                params: dict[str, str] = {
                    "filename": query.release_name,
                    "languages": languages_param,
                    "engine": "local",
                    "subs_per_page": "30",
                }
                if query.media_type in {MediaType.MOVIE, MediaType.TV}:
                    params["type"] = query.media_type.value
                resp = await client.get(
                    f"{self._base_url}/api/v2/files/search",
                    headers=self._headers(),
                    params=params,
                )
                self._update_rate_headers(resp)
                if resp.status_code >= 400:
                    self._raise_for_http_error(resp)
                payload = resp.json()
                parsed = self._parse_subtitles_payload(payload, query)
                if parsed:
                    return parsed

            # 2) Standard /api/v2/subtitles/search by ID or film_name
            search_params: dict[str, str] = {
                "languages": languages_param,
                "unpack": "1",
            }
            if query.subdl_id:
                search_params["sd_id"] = query.subdl_id
            elif imdb_str:
                search_params["imdb_id"] = imdb_str
            elif query.tmdb_id is not None and query.media_type in {MediaType.MOVIE, MediaType.TV}:
                search_params["tmdb_id"] = str(query.tmdb_id)
                search_params["type"] = query.media_type.value
            else:
                search_params["film_name"] = query.query

            if query.media_type in {MediaType.MOVIE, MediaType.TV}:
                search_params["type"] = query.media_type.value
            if query.media_type == MediaType.TV:
                if query.season is not None:
                    search_params["season"] = str(query.season)
                if query.episode is not None:
                    search_params["episode"] = str(query.episode)
                if whole_season:
                    search_params["full_season"] = "1"

            resp = await client.get(
                f"{self._base_url}/api/v2/subtitles/search",
                headers=self._headers(),
                params=search_params,
            )
            self._update_rate_headers(resp)
            if resp.status_code >= 400:
                self._raise_for_http_error(resp)
            payload = resp.json()
            results = self._parse_subtitles_payload(payload, query)
            if results or imdb_str or query.tmdb_id is not None or query.subdl_id:
                return results

            # 3) Fallback: resolve title via /movies/search -> sd_id -> /subtitles/search
            candidates = await self._search_titles(query.query, query.media_type)
            if not candidates:
                return []

            best_cand = self._pick_best_title_candidate(candidates, query)
            if not best_cand or not best_cand.get("sd_id"):
                return []

            follow_params: dict[str, str] = {
                "sd_id": str(best_cand["sd_id"]),
                "languages": languages_param,
                "unpack": "1",
            }
            if query.media_type in {MediaType.MOVIE, MediaType.TV}:
                follow_params["type"] = query.media_type.value
            if query.season is not None:
                follow_params["season"] = str(query.season)
            if query.episode is not None:
                follow_params["episode"] = str(query.episode)
            if whole_season:
                follow_params["full_season"] = "1"

            sub_resp = await client.get(
                f"{self._base_url}/api/v2/subtitles/search",
                headers=self._headers(),
                params=follow_params,
            )
            self._update_rate_headers(sub_resp)
            if sub_resp.status_code >= 400:
                self._raise_for_http_error(sub_resp)
            return self._parse_subtitles_payload(sub_resp.json(), query, fallback_media=best_cand)

        return await self.execute_with_resilience("search", _do_search)

    async def identify_media(self, parsed: ParsedQuery) -> list[MediaCandidate]:
        """Find movie and series candidates without downloading subtitle results."""

        async def lookup() -> list[MediaCandidate]:
            items = await self._search_titles(parsed.clean_title, parsed.media_type)
            candidates: dict[str, MediaCandidate] = {}
            for item in items:
                title = item.get("name")
                subdl_id = item.get("sd_id")
                media_type = item.get("type")
                if not title or not subdl_id or media_type not in {"movie", "tv"}:
                    continue
                year = item.get("year")
                tmdb_id = item.get("tmdb_id")
                candidates[str(subdl_id)] = MediaCandidate(
                    title=str(title),
                    release_year=int(year) if str(year).isdigit() else None,
                    media_type=MediaType(media_type),
                    imdb_id=_format_imdb_id(str(item.get("imdb_id") or "")),
                    tmdb_id=int(tmdb_id) if str(tmdb_id).isdigit() else None,
                    subdl_id=str(subdl_id),
                    source="subdl",
                )
            return list(candidates.values())

        return await self.execute_with_resilience("search", lookup)

    async def _search_titles(self, title: str, media_type: MediaType) -> list[dict[str, Any]]:
        params = {"q": title, "limit": "6"}
        if media_type != MediaType.UNKNOWN:
            params["type"] = media_type.value
        response = await self._get_client().get(
            f"{self._base_url}/api/v2/movies/search",
            headers=self._headers(),
            params=params,
        )
        self._update_rate_headers(response)
        if response.status_code >= 400:
            self._raise_for_http_error(response)
        results = response.json().get("results") or []
        return [item for item in results if isinstance(item, dict)]

    def _pick_best_title_candidate(
        self, candidates: list[dict[str, Any]], query: SubtitleSearchQuery
    ) -> dict[str, Any] | None:
        if not candidates:
            return None
        if query.release_year is not None:
            for cand in candidates:
                if cand.get("year") == query.release_year:
                    return cand
        return candidates[0]

    def _resolve_url(self, raw_url: str | None) -> str | None:
        if not raw_url or not isinstance(raw_url, str):
            return None
        stripped = raw_url.strip()
        if stripped.startswith("/subtitle/"):
            return urljoin(f"{self._download_base_url}/", stripped.lstrip("/"))
        if stripped.startswith("/"):
            return urljoin(f"{self._base_url}/", stripped.lstrip("/"))
        return stripped

    def _parse_subtitles_payload(
        self,
        payload: dict[str, Any],
        query: SubtitleSearchQuery,
        *,
        fallback_media: dict[str, Any] | None = None,
    ) -> list[SubtitleResult]:
        if payload.get("status") is False:
            return []

        media_info = fallback_media or {}
        if not media_info:
            results_list = payload.get("results") or []
            if isinstance(results_list, list) and results_list:
                media_info = results_list[0] if isinstance(results_list[0], dict) else {}

        raw_match = payload.get("match")
        match_obj: dict[str, Any] = raw_match if isinstance(raw_match, dict) else {}
        media_title = str(media_info.get("name") or match_obj.get("title") or query.query)
        media_imdb = _format_imdb_id(
            str(media_info.get("imdb_id") or match_obj.get("imdb_id") or "")
        )

        subtitles = payload.get("subtitles") or []
        if not isinstance(subtitles, list):
            return []

        allowed_langs = {lang for raw in query.languages if (lang := normalize_language(raw))}
        parsed_results: list[SubtitleResult] = []

        for item in subtitles:
            if not isinstance(item, dict):
                continue

            raw_lang = item.get("lang") or item.get("language")
            lang_code = normalize_language(str(raw_lang) if raw_lang else None)
            if not lang_code or (allowed_langs and lang_code not in allowed_langs):
                continue

            n_id = item.get("n_id")
            raw_url = item.get("url")
            unpack_files = item.get("unpack_files") or []
            is_pack = bool(item.get("full_season"))
            unpack_count = len(unpack_files) if isinstance(unpack_files, list) else 0
            episode_lookup = query.season is not None and query.episode is not None

            # Prefer matching episode inside unpack_files when SubDL returns unpacked entries
            chosen_unpack: dict[str, Any] | None = None
            if unpack_count and (episode_lookup or (not is_pack and unpack_count == 1)):
                chosen_unpack = self._pick_unpack_file(unpack_files, query)

            file_id = str(n_id or (chosen_unpack or {}).get("file_n_id") or raw_url or "")
            if not file_id:
                continue

            release_name = str(
                item.get("release_name")
                or (chosen_unpack or {}).get("name")
                or item.get("name")
                or media_title
            ).strip()

            unpack_url = self._resolve_url((chosen_unpack or {}).get("url"))
            archive_url = self._resolve_url(str(raw_url) if raw_url else None)
            download_url = unpack_url or archive_url
            ext = "zip" if is_pack and not unpack_url else "srt"
            name_for_ext = str((chosen_unpack or {}).get("name") or release_name)
            if "." in name_for_ext:
                cand_ext = name_for_ext.rsplit(".", 1)[-1].lower()
                if cand_ext in {"srt", "ass", "ssa", "vtt", "zip"}:
                    ext = cand_ext
            elif download_url and urlsplit(download_url).path.lower().endswith(".zip") and not n_id:
                ext = "zip"

            parsed_attrs = extract_release_attributes(release_name)
            raw_score = item.get("match_score")
            provider_match_score = float(raw_score) if isinstance(raw_score, (int, float)) else None

            parsed_results.append(
                SubtitleResult(
                    provider=self.name,
                    provider_file_id=file_id,
                    media_id=media_imdb,
                    title=media_title,
                    language=lang_code,
                    release_name=release_name,
                    file_format=ext,
                    fps=None,  # SubDL search response does not reliably supply FPS
                    resolution=parsed_attrs["resolution"],
                    source_type=parsed_attrs["source_type"],
                    codec=parsed_attrs["codec"],
                    release_group=parsed_attrs["release_group"],
                    downloads=int(item.get("downloads") or item.get("download_count") or 0),
                    rating=None,
                    upload_date=None,
                    download_url=download_url,
                    provenance=[self.name],
                    cacheable_file=True,
                    metadata={
                        "n_id": n_id,
                        "sd_id": media_info.get("sd_id") or match_obj.get("sd_id"),
                        "author": item.get("author"),
                        "comment": item.get("comment"),
                        "hearing_impaired": bool(item.get("hi", False)),
                        "full_season": is_pack,
                        "provider_match_score": provider_match_score,
                        "unpack_count": unpack_count,
                        "unpack_url": unpack_url,
                        "archive_url": archive_url,
                        "season_number": query.season,
                        "episode_number": query.episode,
                        "year": media_info.get("year") or match_obj.get("year"),
                    },
                )
            )
        return parsed_results

    def _pick_unpack_file(
        self, unpack_files: list[Any], query: SubtitleSearchQuery
    ) -> dict[str, Any] | None:
        valid_entries = [u for u in unpack_files if isinstance(u, dict)]
        if not valid_entries:
            return None
        if query.season is None or query.episode is None:
            return valid_entries[0]

        for entry in valid_entries:
            tags = episode_tags(str(entry.get("name") or ""))
            if (query.season, query.episode) in tags:
                return entry
            if (
                not tags
                and str(entry.get("episode")) == str(query.episode)
                and str(entry.get("season")) in {"0", str(query.season)}
            ):
                return entry
        return None

    async def download(self, result: SubtitleResult) -> DownloadedSubtitle:
        async def _do_download() -> DownloadedSubtitle:
            client = self._get_client()
            n_id = result.metadata.get("n_id")
            unpack_count = int(result.metadata.get("unpack_count") or 0)
            is_pack = bool(result.metadata.get("full_season")) or unpack_count > 1
            wants_episode = result.metadata.get("episode_number") is not None
            unpack_url = result.metadata.get("unpack_url")
            api_url = (
                f"{self._base_url}/api/v2/subtitles/{quote(str(n_id), safe='')}/download"
                if n_id
                else None
            )
            archive_url = f"{api_url}?format=zip" if api_url else result.metadata.get("archive_url")

            if wants_episode and unpack_url:
                target_url = unpack_url
            elif is_pack:
                target_url = archive_url or result.download_url
            elif api_url:
                target_url = f"{api_url}?format=file"
            else:
                target_url = result.download_url
            if not target_url:
                raise ProviderError(
                    "SubDL result has neither n_id nor download_url",
                    provider_name=self.name,
                    retryable=False,
                )

            async def fetch(url: str) -> tuple[bytes, str, str | None]:
                safe_url = validate_download_url(url, allowed_hosts=SUBDL_ALLOWED_DOWNLOAD_HOSTS)
                use_auth = urlsplit(safe_url).netloc == urlsplit(self._base_url).netloc
                headers = self._headers() if use_auth else {"Accept": "*/*"}
                return await self._stream_download(client, safe_url, headers)

            try:
                content, content_type, disp_filename = await fetch(target_url)
            except ProviderError as exc:
                if (
                    exc.status_code not in {404, 409}
                    or not archive_url
                    or archive_url == target_url
                ):
                    raise
                content, content_type, disp_filename = await fetch(archive_url)

            default_ext = f".{result.file_format}"
            if content[:2] == b"PK" or "zip" in content_type.lower():
                default_ext = ".zip"

            raw_name = disp_filename or f"{result.release_name}{default_ext}"
            safe_name = sanitize_filename(
                raw_name,
                fallback_stem=f"{result.title}_{result.language}",
                default_extension=default_ext,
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
                attribution_note="Source: SubDL.com",
            )

        return await self.execute_with_resilience("download", _do_download)

    async def _stream_download(
        self, client: httpx.AsyncClient, url: str, headers: dict[str, str]
    ) -> tuple[bytes, str, str | None]:
        chunks: list[bytes] = []
        total = 0
        async with self._open_download_stream(
            client, url, allowed_hosts=SUBDL_ALLOWED_DOWNLOAD_HOSTS, headers=headers
        ) as resp:
            self._update_rate_headers(resp)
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
            content_type = resp.headers.get("Content-Type", "")
            disp = resp.headers.get("Content-Disposition", "")
            disp_filename: str | None = None
            if "filename=" in disp:
                part = disp.split("filename=", 1)[1].strip().strip('"').strip("'")
                if part:
                    disp_filename = part

            async for chunk in resp.aiter_bytes(chunk_size=65536):
                total += len(chunk)
                if total > self._max_download_size_bytes:
                    raise FileTooLargeError(
                        f"Downloaded bytes exceeded limit {self._max_download_size_bytes}",
                        user_message="The subtitle file exceeds the maximum allowed size.",
                    )
                chunks.append(chunk)
        return b"".join(chunks), content_type, disp_filename

    async def health_check(self) -> ProviderHealthStatus:
        if not self.enabled or not self.is_configured:
            return self.build_health_snapshot(
                healthy=False,
                error="Disabled or missing SUBDL_API_KEY",
            )

        start = time.monotonic()
        try:
            client = self._get_client()
            async with asyncio.timeout(self.timeout_seconds):
                resp = await client.get(
                    f"{self._base_url}/api/v2/me",
                    headers=self._headers(),
                )
            latency_ms = int((time.monotonic() - start) * 1000)
            self._update_rate_headers(resp)
            if resp.status_code >= 400:
                self._raise_for_http_error(resp)
            data = resp.json()
            search_usage = ((data.get("usage") or {}).get("search")) or {}
            if isinstance(search_usage.get("remaining"), int):
                self.last_quota_remaining = search_usage["remaining"]
            if isinstance(search_usage.get("limit"), int):
                self.last_quota_limit = search_usage["limit"]
            return self.build_health_snapshot(healthy=True, latency_ms=latency_ms)
        except Exception as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            return self.build_health_snapshot(
                healthy=False,
                latency_ms=latency_ms,
                error=str(exc),
            )

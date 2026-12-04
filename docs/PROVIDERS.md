# Subtitle Provider Architecture & Integration Guide

## 1. Provider Contract (`app/providers/base.py`)

Every subtitle provider subclasses `BaseProvider` and implements:

- `is_configured -> bool`: Returns `True` when required API credentials are present. Missing credentials do not crash application startup; the provider is simply marked unconfigured and skipped.
- `async def search(self, query: SubtitleSearchQuery) -> list[SubtitleResult]`: Accepts normalized media query parameters and returns normalized `SubtitleResult` objects.
- `async def download(self, result: SubtitleResult) -> DownloadedSubtitle`: Fetches the subtitle payload securely with byte limits and returns `DownloadedSubtitle`.
- `async def health_check(self) -> ProviderHealthStatus`: Probes provider availability with minimal/zero quota impact.

### Built-in Resilience (`execute_with_resilience`)

All provider requests run through `execute_with_resilience`, which provides:
1. Per-provider `asyncio.Semaphore` concurrency cap.
2. Per-provider `asyncio.timeout`.
3. Exponential backoff with jitter for retryable errors (`TimeoutError`, `httpx.RequestError`, HTTP `429`, HTTP `5xx`).
4. Per-provider `CircuitBreaker` (`closed` -> `open` -> `half_open`) to fail fast during upstream outages.

## 2. Implemented Providers

### OpenSubtitles Official REST API v1 (`app/providers/opensubtitles.py`)
- **Base URL**: `https://api.opensubtitles.com/api/v1` (automatically switches to `https://vip-api.opensubtitles.com/api/v1` if returned by `/login`).
- **Headers**: `Api-Key`, `User-Agent`, `Accept: application/json`, and `Authorization: Bearer <jwt>` when logged in.
- **Authentication**: Optional `OPENSUBTITLES_USERNAME` / `OPENSUBTITLES_PASSWORD` via `POST /login` protected by an `asyncio.Lock` and JWT `exp` claim tracking.
- **Search**: `GET /subtitles` with alphabetically sorted lowercase parameters (`imdb_id` / `parent_imdb_id`, `tmdb_id` / `parent_tmdb_id`, `season_number`, `episode_number`, `languages`, `type`, `moviehash`, `query`).
- **Download**: `POST /download` with `{"file_id": <int>}` returning a temporary link (never cached) followed by SSRF-validated streaming download.
- **Health Check**: `GET /infos/formats`.
- **Verification Note**: Tested via mocked HTTP contracts (`tests/integration/test_providers.py`). Live verification requires `OPENSUBTITLES_API_KEY` (and optional login credentials) via `python -m scripts.check_providers`.

### SubDL Official API v2 (`app/providers/subdl.py`)
- **Base URL**: `https://api.subdl.com` (downloads may resolve to `https://dl.subdl.com` or `/api/v2/subtitles/{nId}/download`).
- **Headers**: `Authorization: Bearer <SUBDL_API_KEY>`, `Accept: application/json`.
- **Search**:
  1. Filename-style queries without external IDs use `GET /api/v2/files/search`.
  2. Standard searches use `GET /api/v2/subtitles/search` with `imdb_id`, `tmdb_id` + `type`, or `film_name`, `languages`, `season`, `episode`, and `unpack=1`.
  3. Fallback title discovery via `GET /api/v2/movies/search` -> `sd_id` -> `/api/v2/subtitles/search`.
- **Download**: Uses `GET /api/v2/subtitles/{n_id}/download?format=file` or SSRF-validated `unpack_files[].url` for multi-file archives.
- **Health Check**: `GET /api/v2/me` (quota-exempt account & usage endpoint).
- **Verification Note**: Tested via mocked HTTP contracts (`tests/integration/test_providers.py`). Live verification requires `SUBDL_API_KEY` via `python -m scripts.check_providers`.

## 3. Adding a Future Provider

1. Create `app/providers/my_provider.py` inheriting from `BaseProvider`.
2. Add configuration fields to `Settings` in `app/core/config.py` and `.env.example`.
3. Register an instance in `build_container()` (`app/main.py`) and `startup()` (`app/workers/settings.py`).
4. Add provider-specific reliability weight in `RankingService` if desired.
5. Add mocked HTTP contract tests under `tests/integration/`.

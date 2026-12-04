# Architecture Overview

## 1. Design Style: Modular Monolith

The bot is designed as a single deployable codebase split into cleanly decoupled layers (`bot`, `services`, `providers`, `database`, `workers`, `core`) running as two runtime processes (`bot` and `worker`) backed by PostgreSQL and Redis. This avoids microservice network overhead while keeping provider adapters, business logic, and Telegram transport completely isolated.

## 2. Layer Responsibilities

- **Telegram Interface (`app/bot/`)**:
  - Thin handlers that parse Telegram commands/callbacks and immediately delegate to application services.
  - `LoggingAndRateLimitMiddleware` injects per-update correlation IDs and enforces global throughput limits.
  - `ServiceMiddleware` injects `ServiceContainer` and `Settings` as outer middleware so filters (such as `AdminFilter`) and handlers share explicit dependencies without global mutable singletons.
- **Application Services (`app/services/`)**:
  - `MediaIdentificationService`: Regex-based query parser (handling movie years, `S02E03`, `1x05`, scene filenames, and IMDb IDs without aggressively stripping numeric titles like `1917`), plus optional TMDB metadata lookup cached for 24 hours.
  - `SubtitleAggregationService`: Queries all active providers concurrently via `asyncio.gather`, isolates per-provider failures, caches results in Redis (`1800s` non-empty / `300s` empty), and records usage/error metrics.
  - `RankingService`: Evaluates Release Name (30), FPS (20), Resolution/Source (15), Media ID (15), Metadata Quality (10), and Provider Reliability (10). Missing metadata is excluded from the normalization denominator rather than fabricated, and `ScoreBreakdown.explanation` explicitly separates verified matches from estimated matches.
  - `DeduplicationService`: Collapses identical entries across providers by `(provider, provider_file_id)`, file hash, or normalized `(language, media_id, release_name, format, resolution, source, codec, group, fps)` while merging `provenance` and keeping distinct releases separate.
  - `DownloadService` & `DeliveryService`: Enforces SSRF URL validation, streaming size limits, safe ZIP traversal/bomb checks (`app/utils/archive.py`), binary/HTML signature rejection, UTF-8 / `cp1256` Persian encoding normalization (`app/utils/subtitle_validator.py`), temporary file cleanup, and resilient Telegram document uploads.

## 3. Compact Callback State Strategy

Telegram limits inline keyboard `callback_data` to **64 bytes**. Instead of embedding release metadata or URLs into buttons, `SearchService` persists `SearchSessionState` in Redis keyed by a 10-character `session_id`, and assigns compact `result_id`s (`r0`, `r1`, ...). All callbacks (`med:<sid>:<idx>`, `lng:<sid>:<lang>`, `pg:<sid>:<lang>:<page>`, `dl:<sid>:<rid>`) stay under 30 bytes and enforce ownership by `telegram_user_id`.

## 4. Security Controls

- **SSRF Protection (`validate_download_url`)**: Enforces `https://`, rejects embedded credentials, rejects private/loopback/link-local IPs and `.local` hosts, and restricts download links to provider-specific host allowlists.
- **Archive Safety (`validate_zip_archive`)**: Rejects `..`, absolute/drive paths, null bytes, symlinks, excessive entry counts, excessive compression ratios, and uncompressed size bombs before extraction.
- **Content Safety (`validate_subtitle_content`)**: Rejects PE/ELF/PDF/HTML/null-byte payloads and normalizes valid `.srt`/`.ass`/`.ssa`/`.vtt` content to UTF-8.
- **User Isolation**: `DownloadRepository.get_user_download_by_id` and `get_user_downloads` always filter by internal `user_id`.
- **Log Redaction**: `SecretRedactionFilter` scrubs configured keys, `Bearer` / `Api-Key` headers, and Telegram bot tokens from all logs.

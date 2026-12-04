# Multi-Source Telegram Subtitle Aggregator

A production-oriented Telegram bot built with Python, `aiogram` 3.x, PostgreSQL, Redis, and ARQ that searches multiple legitimate subtitle providers concurrently, deduplicates and ranks results transparently, validates downloaded files, and delivers Persian and English subtitles directly through Telegram.

---

## Features

- **Multi-Provider Aggregation**: Queries OpenSubtitles REST API v1 and SubDL API v2 concurrently with strict per-provider timeouts, concurrency limits, retries with exponential backoff + jitter, and circuit breakers.
- **Movie & TV Series Support**: Parses titles, years, `S02E03`, `1x05`, release filenames (`The.Dark.Knight.2008.1080p.BluRay.x264-SPARKS.mkv`), and IMDb IDs (`tt0816692`). Optional TMDB metadata identification with interactive disambiguation.
- **Persian & English Subtitles**: Normalizes provider language tags (`fa`, `per`, `fas`, `farsi`, `en`, `eng`, etc.), preserves Unicode/Persian characters, and converts legacy `windows-1256` (`cp1256`) Persian subtitles to clean UTF-8.
- **Transparent Compatibility Ranking**: Configurable weighted scoring (Release Name, FPS, Resolution/Source, Media ID, Metadata Quality, Provider Reliability) normalized over available metadata without fabricating missing fields, plus human-readable score explanations.
- **Release-Aware Deduplication**: Merges identical entries across providers while keeping provenance (`opensubtitles, subdl`) and keeping distinct releases (`1080p.BluRay` vs `720p.WEBRip`, different FPS) separate.
- **Safe File Delivery**: Supports `.srt`, `.ass`, `.ssa`, `.vtt`, and validated `.zip` archives with SSRF protection, archive traversal (Zip Slip) protection, zip-bomb bounds, executable/HTML rejection, and automatic temporary file cleanup.
- **Caching & Rate Limiting**: Redis-backed caching (configurable TTLs), distributed locks, per-user search/download rate limits, global throughput guard, and daily provider quota tracking.
- **Observability & Admin Controls**: Structured JSON logging with automatic secret redaction, PostgreSQL audit/usage tables, health checks, and protected admin commands (`/admin`, `/admin_stats`, `/admin_providers`, `/admin_health`, `/admin_broadcast`).

---

## Architecture

The project is structured as a **modular monolith** with strict separation between Telegram handlers, application services, provider adapters, and infrastructure:

```
Telegram Interface (app/bot/)
        │  Thin handlers, FSM states, compact inline keyboards (<64 bytes), rate-limit middleware
        ▼
Application Layer (app/services/)
        ├── MediaIdentificationService   (query parsing + optional TMDB metadata)
        ├── SubtitleAggregationService   (concurrent search, failure isolation, Redis cache)
        ├── RankingService               (configurable weighted scoring & explanations)
        ├── DeduplicationService         (release-aware dedup + provenance)
        ├── SearchService                (orchestration, Redis callback state, DB telemetry)
        ├── DownloadService              (SSRF-checked fetch, archive & encoding validation)
        ├── DeliveryService              (Telegram upload & error handling)
        ├── UserService                  (preferences, stats, isolated download history)
        └── AdminService                 (stats, health, provider toggles, broadcasts)
        │
        ▼
Provider Layer (app/providers/)
        ├── BaseProvider                 (semaphore, timeout, backoff+jitter, circuit breaker)
        ├── OpenSubtitlesProvider        (official REST API v1)
        ├── SubDLProvider                (official API v2)
        └── ProviderRegistry
        │
        ▼
Infrastructure (app/database/, app/core/, app/workers/)
        ├── PostgreSQL + SQLAlchemy 2.x + Alembic
        ├── Redis (caching, rate limits, callback sessions, FSM storage)
        └── ARQ Workers (background search/download, health refresh, temp cleanup, stats)
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for detailed design rationale.

---

## Technology Stack

- **Language**: Python 3.11+ / 3.12 (Docker image uses `python:3.12-slim`)
- **Bot Framework**: `aiogram` 3.17
- **HTTP Client**: `httpx` (async)
- **Database**: PostgreSQL 16, `SQLAlchemy` 2.x (async), `asyncpg`, `Alembic`
- **Cache & Queue**: Redis 7, `redis.asyncio`, `ARQ`
- **Validation & Config**: `Pydantic` v2, `pydantic-settings`
- **Testing & Quality**: `pytest`, `pytest-asyncio`, `fakeredis`, `aiosqlite`, `Ruff`, `mypy`
- **Containers**: Docker & Docker Compose

---

## Installation & Setup

### 1. Clone the Repository

```bash
git clone <your-repo-url> subtitle-telegram-bot
cd subtitle-telegram-bot
```

### 2. Environment Configuration

Copy `.env.example` to `.env` and fill in your credentials:

```bash
cp .env.example .env
```

Required and optional environment variables:

| Variable | Required | Description |
|---|---|---|
| `BOT_TOKEN` | Yes | Telegram Bot API token from `@BotFather` |
| `ADMIN_IDS` | Recommended | Comma-separated Telegram user IDs authorized for `/admin*` commands |
| `DATABASE_URL` | Yes | Async SQLAlchemy DSN (`postgresql+asyncpg://...`) |
| `REDIS_URL` | Yes | Redis DSN (`redis://redis:6379/0`) |
| `OPENSUBTITLES_API_KEY` | At least 1 provider | OpenSubtitles REST API v1 Consumer Key |
| `OPENSUBTITLES_USER_AGENT` | With OpenSubtitles | App identifier, e.g. `SubtitleAggregatorBot v1.0.0` |
| `OPENSUBTITLES_USERNAME` | Optional | OpenSubtitles account username (increases daily download allowance) |
| `OPENSUBTITLES_PASSWORD` | Optional | OpenSubtitles account password |
| `SUBDL_API_KEY` | At least 1 provider | SubDL API v2 Bearer key |
| `TMDB_ENABLED` | Optional (`false`) | Enable TMDB metadata identification (`true`/`false`) |
| `TMDB_API_KEY` | If `TMDB_ENABLED=true` | TMDB API v3 key (used strictly for metadata identification) |
| `TMDB_PROXY_URL` | Optional | HTTP proxy URL for TMDB requests when direct access is unavailable |

### 3. Telegram Bot Setup

1. Message `@BotFather` on Telegram and run `/newbot`.
2. Copy the issued token into `BOT_TOKEN` in `.env`.
3. Obtain your numeric Telegram user ID (e.g. via `@userinfobot`) and add it to `ADMIN_IDS`.

The first `/start` asks the user to choose Persian or English for the bot interface.
Use `/ui_language` to change it and `/language` to filter subtitle languages independently.
To use inline search, enable inline mode in BotFather with `/setinline`, then type
`@your_bot_username Dune 2021` in any chat. Select a title to share a card with a
button that opens subtitle search in the bot’s private chat. A shared card can be
opened for 24 hours.

Search titles in English or Persian. For series, use forms such as
`Stranger Things season2 ep3` or `چیزهای عجیب فصل ۲ قسمت ۳`.
After choosing a show, you can also send `s2` or `ep3` as a follow-up.
When available, Persian aliases are resolved using [Wikidata](https://www.wikidata.org/).

### 4. Provider API Setup

- **OpenSubtitles**: Register an API consumer in your OpenSubtitles profile (`https://www.opensubtitles.com/consumers`) to obtain `OPENSUBTITLES_API_KEY`. Optionally set `OPENSUBTITLES_USERNAME` and `OPENSUBTITLES_PASSWORD` for account-level daily download quotas via `POST /login`.
- **SubDL**: Create a free or Pro API key in your SubDL panel (`https://subdl.com/panel/api`) and set `SUBDL_API_KEY`.
- **TMDB (Optional)**: Obtain a TMDB v3 API key if you want automatic title disambiguation across movies/TV shows.

Note: If live credentials are absent in CI or local development, all mocked unit/integration tests run without network access. Once credentials are added to `.env`, run `python -m scripts.check_providers` to verify live connectivity.

---

## Docker Deployment (Recommended)

Ensure `.env` is configured, then start the entire stack (`postgres`, `redis`, `migrate`, `bot`, `worker`):

```bash
docker compose up -d --build
```

What happens automatically:
1. `postgres` and `redis` start with persistent volumes and health checks.
2. `migrate` runs `alembic upgrade head` once PostgreSQL is healthy.
3. `bot` (`python -m app.main`) and `worker` (`arq app.workers.settings.WorkerSettings`) start as separate non-root containers.

Check container status and logs:

```bash
docker compose ps
docker compose logs -f bot worker
```

Stop the stack:

```bash
docker compose down
```

---

## Shared hosting / cPanel

Use this profile on a single shared-hosting account that allows long-running
processes and provides Terminal or SSH, Bash, `flock`, and Python 3.11 or newer.
The bot polls Telegram, stores user data in `data/bot.sqlite3`, and keeps
search sessions, rate limits, and inline links in a local cache under `data/cache`.

1. Clone the repository outside `public_html`. Use the Python virtualenv created
   by **Setup Python App**, or create a local one with `python3 -m venv .venv`.
2. From the project directory, create a private environment file and install
   the dependencies:

   ```bash
   cp -n .env.example .env
   chmod 600 .env
   .venv/bin/python -m pip install -r requirements.txt
   ```

   Set `BOT_TOKEN`, at least one subtitle API key, and `CPANEL_MODE=true` in
   `.env`. Use an empty proxy setting if this server can reach the API directly.
   The cPanel profile uses SQLite and disables ARQ workers.
3. Run the supervisor from Terminal for the first check:

   ```bash
   bash deploy/run_forever.sh
   ```

   It applies the migrations before polling. In a separate terminal, check
   `tail -f data/polling.log`. Test `/start` in Telegram, then press
   `Ctrl+C` in the supervisor terminal.
4. In **cPanel → Cron Jobs**, add the following command at a suitable interval
   such as every five minutes. Replace the home path with your account’s path:

   ```bash
   bash /home/USER/subtitle-telegram-bot/deploy/keepalive.sh
   ```

   If you use cPanel’s own virtualenv, pass its Python executable as the second
   path in either script, for example
   `bash deploy/run_forever.sh /home/USER/virtualenv/subtitle-telegram-bot/3.12/bin/python`.
   The supervisor restarts the bot after exits, and the lock prevents duplicate
   polling processes from this checkout when Cron runs again.

Logs are in `data/polling.log` and `data/supervisor.log`. The SQLite database
starts empty and uses its own data directory. Back up `data/bot.sqlite3` using
SQLite’s backup facility or copy it while the bot is stopped.

## Database Setup, Migrations, Backup & Restore

### Running Migrations

With Docker Compose:
```bash
docker compose run --rm migrate
# or
docker compose exec bot alembic upgrade head
```

Locally:
```bash
alembic upgrade head
```

Create a new migration after editing ORM models:
```bash
alembic revision --autogenerate -m "describe change"
```

### Backup & Restore (PostgreSQL)

Backup:
```bash
docker compose exec -T postgres pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc > backup_$(date +%Y%m%d_%H%M%S).dump
```

Restore:
```bash
cat backup_file.dump | docker compose exec -T postgres pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists
```

---

## Local Development

1. Create a virtual environment and install development dependencies:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements-dev.txt
   ```
2. Start local PostgreSQL and Redis (or reuse Docker for infra only):
   ```bash
   docker compose up -d postgres redis
   ```
3. Run migrations:
   ```bash
   alembic upgrade head
   ```
4. Start the bot and worker in separate terminals:
   ```bash
   python -m app.main
   ```
   ```bash
   arq app.workers.settings.WorkerSettings
   ```

---

## Running Tests & Quality Checks

All automated tests use mocked HTTP responses (`httpx.MockTransport`), `fakeredis`, and in-memory `aiosqlite` so they never require live API keys:

```bash
pytest -v
```

Run linting, formatting check, and static type checking:

```bash
ruff check app/ tests/ migrations/ scripts/
ruff format --check app/ tests/ migrations/ scripts/
mypy app/
```

Optional live provider smoke test (requires real keys in `.env`):

```bash
python -m scripts.check_providers
```

---

## Adding a New Subtitle Provider

1. Create a new adapter class in `app/providers/<provider_name>.py` subclassing `BaseProvider`.
2. Implement `is_configured`, `search()`, `download()`, and `health_check()`.
3. Wrap outbound API calls with `self.execute_with_resilience(...)` and validate any external download URLs via `validate_download_url(...)`.
4. Register the new provider inside `app/main.py` (`build_container`) and `app/workers/settings.py`.

See [docs/PROVIDERS.md](docs/PROVIDERS.md) for the complete provider implementation guide.

---

## Troubleshooting

- **Bot fails to start with `ConfigurationError`**: Ensure `BOT_TOKEN` in `.env` is set to a valid token from `@BotFather`.
- **Provider returns `403` on OpenSubtitles**: Verify `OPENSUBTITLES_API_KEY` and ensure `OPENSUBTITLES_USER_AGENT` follows `<AppName> v<Version>` format.
- **OpenSubtitles download quota reached (`406`)**: Anonymous keys are capped at 5 downloads/24h per IP; configure `OPENSUBTITLES_USERNAME` and `OPENSUBTITLES_PASSWORD` or upgrade your OpenSubtitles consumer plan.
- **No results found**: Check `/admin_providers` to confirm at least one provider is enabled, configured, and healthy.
- **Telegram `callback_data` expired**: Inline search menus expire after `CACHE_TTL_CALLBACK_SECONDS` (default 30 minutes); run a new search.

---

## Known Limitations

- Live provider integration against OpenSubtitles and SubDL production APIs requires valid user-supplied API keys in `.env`; CI tests validate the verified API contracts using mocked HTTP transports.
- Docker container builds should be run on a host with Docker Engine installed (`docker compose up -d --build`).
- In-memory circuit breaker state is per-process (`bot` and `worker` maintain independent circuit state, while Redis/PostgreSQL store shared health snapshots and quota counters).
- Multi-file season packs downloaded without a specific `SxxExx` episode are delivered as validated `.zip` archives rather than guessing an episode.

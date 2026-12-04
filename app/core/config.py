"""Application configuration powered by pydantic-settings."""

from __future__ import annotations

import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Typed runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Telegram
    bot_token: SecretStr = Field(default=SecretStr(""))
    telegram_proxy_url: SecretStr = Field(default=SecretStr(""))
    admin_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    bot_parse_mode: str = "HTML"

    # App & Logging
    environment: str = "development"
    log_level: str = "INFO"
    log_json: bool = True
    cpanel_mode: bool = False
    cpanel_data_dir: Path = Path("data")

    # Database
    database_url: str = (
        "postgresql+asyncpg://subtitle_bot:change_me_strong_password@postgres:5432/subtitle_bot"
    )
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_echo: bool = False

    # Redis & ARQ
    redis_url: str = "redis://redis:6379/0"
    arq_max_jobs: int = 10
    arq_job_timeout_seconds: int = 120
    enable_background_workers: bool = True

    # OpenSubtitles REST API v1
    opensubtitles_enabled: bool = True
    opensubtitles_api_key: SecretStr = Field(default=SecretStr(""))
    opensubtitles_user_agent: str = "SubtitleAggregatorBot v1.0.0"
    opensubtitles_username: str = ""
    opensubtitles_password: SecretStr = Field(default=SecretStr(""))
    opensubtitles_base_url: str = "https://api.opensubtitles.com/api/v1"
    opensubtitles_timeout_seconds: float = 15.0
    opensubtitles_max_concurrency: int = 4
    opensubtitles_daily_download_limit: int = 20

    # SubDL API v2
    subdl_enabled: bool = True
    subdl_api_key: SecretStr = Field(default=SecretStr(""))
    subdl_base_url: str = "https://api.subdl.com"
    subdl_download_base_url: str = "https://dl.subdl.com"
    subdl_timeout_seconds: float = 15.0
    subdl_max_concurrency: int = 4
    subdl_daily_search_limit: int = 2000
    subdl_daily_download_limit: int = 50

    # Optional TMDB (metadata only)
    tmdb_enabled: bool = False
    tmdb_api_key: SecretStr = Field(default=SecretStr(""))
    tmdb_proxy_url: SecretStr = Field(default=SecretStr(""))
    tmdb_base_url: str = "https://api.themoviedb.org/3"
    tmdb_timeout_seconds: float = 8.0

    # Provider resilience
    provider_max_retries: int = 2
    provider_retry_base_delay: float = 0.5
    provider_circuit_failure_threshold: int = 5
    provider_circuit_recovery_seconds: int = 60

    # Cache TTLs (seconds)
    cache_ttl_search_seconds: int = 1800
    cache_ttl_empty_search_seconds: int = 300
    cache_ttl_media_seconds: int = 86400
    cache_ttl_provider_health_seconds: int = 60
    cache_ttl_callback_seconds: int = 1800
    cache_ttl_downloaded_file_seconds: int = 3600

    # Rate limits & security
    rate_limit_user_search_per_minute: int = 10
    rate_limit_user_download_per_minute: int = 5
    rate_limit_inline_queries_per_minute: int = 20
    rate_limit_global_requests_per_second: int = 30
    max_download_size_bytes: int = 5 * 1024 * 1024
    max_extracted_archive_size_bytes: int = 10 * 1024 * 1024
    max_archive_entries: int = 50
    temp_dir: Path = Field(default_factory=lambda: Path(tempfile.gettempdir()) / "subtitle-bot")
    results_per_page: int = 5

    # Ranking weights (sum = 100)
    rank_weight_release_name: float = 30.0
    rank_weight_fps: float = 20.0
    rank_weight_resolution_source: float = 15.0
    rank_weight_media_id: float = 15.0
    rank_weight_metadata_quality: float = 10.0
    rank_weight_provider_reliability: float = 10.0

    @field_validator("admin_ids", mode="before")
    @classmethod
    def _parse_admin_ids(cls, value: Any) -> list[int]:
        if value is None or value == "":
            return []
        if isinstance(value, int):
            return [value]
        if isinstance(value, str):
            items = [item.strip() for item in value.split(",") if item.strip()]
            return [int(item) for item in items]
        if isinstance(value, (list, tuple, set)):
            return [int(item) for item in value]
        raise ValueError("ADMIN_IDS must be a comma-separated string or list of integers")

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> str:
        if isinstance(value, str):
            return value.upper().strip()
        return "INFO"

    def is_admin(self, user_id: int | None) -> bool:
        """Return True if the given Telegram user ID is configured as an admin."""
        return user_id is not None and user_id in self.admin_ids

    def secret_values(self) -> list[str]:
        """Return non-empty secret strings for log redaction."""
        secrets = [
            self.bot_token.get_secret_value(),
            self.telegram_proxy_url.get_secret_value(),
            self.opensubtitles_api_key.get_secret_value(),
            self.opensubtitles_password.get_secret_value(),
            self.subdl_api_key.get_secret_value(),
            self.tmdb_api_key.get_secret_value(),
            self.tmdb_proxy_url.get_secret_value(),
        ]
        return [s for s in secrets if s and len(s) >= 6]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    settings = Settings()
    if settings.cpanel_mode:
        data_dir = settings.cpanel_data_dir.resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
        settings.cpanel_data_dir = data_dir
        settings.database_url = f"sqlite+aiosqlite:///{(data_dir / 'bot.sqlite3').as_posix()}"
        settings.temp_dir = data_dir / "tmp"
        settings.enable_background_workers = False
    return settings

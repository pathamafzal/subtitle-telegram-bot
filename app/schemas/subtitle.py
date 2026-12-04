"""Normalized subtitle provider and ranking schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.schemas.media import MediaType


class SubtitleSearchQuery(BaseModel):
    """Normalized query passed to subtitle providers."""

    query: str
    languages: list[str] = Field(default_factory=lambda: ["fa", "en"])
    media_type: MediaType = MediaType.UNKNOWN
    release_year: int | None = None
    season: int | None = None
    episode: int | None = None
    imdb_id: str | None = None
    tmdb_id: int | None = None
    subdl_id: str | None = None
    release_name: str | None = None
    file_hash: str | None = None
    resolution: str | None = None
    source_type: str | None = None
    codec: str | None = None
    release_group: str | None = None
    fps: float | None = None


class ScoreBreakdown(BaseModel):
    """Transparent breakdown of subtitle ranking components."""

    release_name_score: float = 0.0
    fps_score: float = 0.0
    resolution_source_score: float = 0.0
    media_id_score: float = 0.0
    metadata_quality_score: float = 0.0
    provider_reliability_score: float = 0.0
    available_weight_total: float = 0.0
    verified_compatibility: bool = False
    explanation: str = ""


class SubtitleResult(BaseModel):
    """Provider-agnostic normalized subtitle result."""

    result_id: str = ""
    provider: str
    provider_file_id: str
    media_id: str | None = None
    title: str
    language: str
    release_name: str
    file_format: str = "srt"
    fps: float | None = None
    resolution: str | None = None
    source_type: str | None = None
    codec: str | None = None
    release_group: str | None = None
    downloads: int = 0
    rating: float | None = None
    upload_date: datetime | None = None
    download_url: str | None = None
    match_score: float = 0.0
    score_breakdown: ScoreBreakdown | None = None
    provenance: list[str] = Field(default_factory=list)
    cacheable_file: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)


class DownloadedSubtitle(BaseModel):
    """Validated subtitle payload ready for Telegram delivery."""

    provider: str
    provider_file_id: str
    language: str
    file_name: str
    file_format: str
    content: bytes
    file_size_bytes: int
    encoding_used: str = "utf-8"
    from_cache: bool = False
    extracted_from_archive: bool = False
    attribution_note: str | None = None


class ProviderHealthStatus(BaseModel):
    """Live health, circuit breaker, and quota summary for a provider."""

    provider: str
    enabled: bool
    configured: bool
    healthy: bool
    circuit_state: str
    consecutive_failures: int = 0
    last_error: str | None = None
    latency_ms: int | None = None
    quota_remaining: int | None = None
    quota_limit: int | None = None
    checked_at: datetime | None = None

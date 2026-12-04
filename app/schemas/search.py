"""Search orchestration and session state schemas."""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.schemas.media import MediaCandidate, ParsedQuery
from app.schemas.subtitle import SubtitleResult


class ProviderSearchSummary(BaseModel):
    """Execution outcome of a single provider during an aggregated search."""

    provider: str
    succeeded: bool
    result_count: int = 0
    latency_ms: int = 0
    error_message: str | None = None


class AggregatedSearchResponse(BaseModel):
    """Aggregated, deduplicated, and ranked search output."""

    query: ParsedQuery
    selected_media: MediaCandidate | None = None
    results_by_language: dict[str, list[SubtitleResult]] = Field(default_factory=dict)
    all_results: list[SubtitleResult] = Field(default_factory=list)
    provider_summaries: list[ProviderSearchSummary] = Field(default_factory=list)
    cache_hit: bool = False
    all_providers_failed: bool = False
    total_before_dedup: int = 0
    total_after_dedup: int = 0


class SearchSessionState(BaseModel):
    """Short-lived state stored in Redis for inline keyboard pagination & downloads."""

    session_id: str
    telegram_user_id: int
    raw_query: str
    parsed_query: ParsedQuery
    candidates: list[MediaCandidate] = Field(default_factory=list)
    selected_media: MediaCandidate | None = None
    selected_language: str | None = None
    series_episodes: dict[int, list[int]] = Field(default_factory=dict)
    results_by_language: dict[str, list[SubtitleResult]] = Field(default_factory=dict)
    provider_summaries: list[ProviderSearchSummary] = Field(default_factory=list)
    all_providers_failed: bool = False

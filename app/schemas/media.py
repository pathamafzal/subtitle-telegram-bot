"""Media identification and query parsing schemas."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class MediaType(StrEnum):
    MOVIE = "movie"
    TV = "tv"
    UNKNOWN = "unknown"


class ParsedQuery(BaseModel):
    """Structured metadata extracted from a user's raw search text or filename."""

    raw_query: str
    clean_title: str
    release_year: int | None = None
    media_type: MediaType = MediaType.UNKNOWN
    season: int | None = None
    episode: int | None = None
    resolution: str | None = None
    source_type: str | None = None
    codec: str | None = None
    release_group: str | None = None
    imdb_id: str | None = None
    file_hash: str | None = None
    is_filename_style: bool = False


class MediaCandidate(BaseModel):
    """Identified movie or series candidate (from parser or optional TMDB)."""

    title: str
    media_type: MediaType = MediaType.UNKNOWN
    release_year: int | None = None
    imdb_id: str | None = None
    tmdb_id: int | None = None
    subdl_id: str | None = None
    overview: str | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    source: str = "parser"

"""Unit tests for subtitle deduplication and provenance preservation."""

from __future__ import annotations

from app.schemas.subtitle import SubtitleResult
from app.services.deduplication_service import DeduplicationService


def test_dedup_merges_identical_release_across_providers_and_keeps_provenance() -> None:
    dedup = DeduplicationService()
    os_item = SubtitleResult(
        provider="opensubtitles",
        provider_file_id="1001",
        media_id="tt0816692",
        title="Interstellar",
        language="en",
        release_name="Interstellar.2014.1080p.BluRay.x264-SPARKS",
        file_format="srt",
        resolution="1080p",
        source_type="bluray",
        codec="x264",
        release_group="SPARKS",
        fps=23.976,
        match_score=92.0,
    )
    subdl_item = SubtitleResult(
        provider="subdl",
        provider_file_id="n_abc",
        media_id="tt0816692",
        title="Interstellar",
        language="en",
        release_name="Interstellar 2014 1080p BluRay x264 SPARKS",
        file_format="srt",
        resolution="1080p",
        source_type="bluray",
        codec="x264",
        release_group="SPARKS",
        fps=23.976,
        match_score=88.0,
        download_url="https://dl.subdl.com/subtitle/interstellar.srt",
        metadata={"n_id": "n_abc"},
    )

    out = dedup.deduplicate([os_item, subdl_item])
    assert len(out) == 1
    assert out[0].provenance == ["opensubtitles", "subdl"]
    assert out[0].provider == "opensubtitles"
    assert "n_id" not in out[0].metadata
    (alternate,) = out[0].metadata["alternate_sources"]
    assert alternate["download_url"] == subdl_item.download_url
    assert alternate["metadata"] == {"n_id": "n_abc"}


def test_dedup_does_not_merge_distinct_releases_or_fps() -> None:
    dedup = DeduplicationService()
    r1 = SubtitleResult(
        provider="opensubtitles",
        provider_file_id="1",
        media_id="tt0816692",
        title="Interstellar",
        language="fa",
        release_name="Interstellar.2014.1080p.BluRay.x264-SPARKS",
        resolution="1080p",
        source_type="bluray",
        fps=23.976,
    )
    r2 = SubtitleResult(
        provider="subdl",
        provider_file_id="2",
        media_id="tt0816692",
        title="Interstellar",
        language="fa",
        release_name="Interstellar.2014.720p.WEBRip-YTS",
        resolution="720p",
        source_type="webrip",
        fps=25.0,
    )
    out = dedup.deduplicate([r1, r2])
    assert len(out) == 2

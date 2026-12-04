"""Unit tests for the configurable subtitle ranking engine."""

from __future__ import annotations

from app.core.config import Settings
from app.schemas.media import MediaType
from app.schemas.subtitle import SubtitleResult, SubtitleSearchQuery
from app.services.ranking_service import RankingService


def test_ranking_prefers_release_and_fps_match_over_popularity(test_settings: Settings) -> None:
    ranker = RankingService(test_settings)
    query = SubtitleSearchQuery(
        query="The Dark Knight",
        languages=["en"],
        media_type=MediaType.MOVIE,
        release_year=2008,
        imdb_id="tt0468569",
        release_name="The.Dark.Knight.2008.1080p.BluRay.x264-SPARKS",
        resolution="1080p",
        source_type="bluray",
        release_group="SPARKS",
        fps=23.976,
    )

    exact = SubtitleResult(
        provider="opensubtitles",
        provider_file_id="1",
        media_id="tt0468569",
        title="The Dark Knight",
        language="en",
        release_name="The.Dark.Knight.2008.1080p.BluRay.x264-SPARKS",
        fps=23.976,
        resolution="1080p",
        source_type="bluray",
        release_group="SPARKS",
        downloads=12,
        metadata={"from_trusted": True, "year": 2008},
    )
    popular_mismatch = SubtitleResult(
        provider="opensubtitles",
        provider_file_id="2",
        media_id="tt0468569",
        title="The Dark Knight",
        language="en",
        release_name="The.Dark.Knight.2008.720p.WEBRip-YTS",
        fps=25.0,
        resolution="720p",
        source_type="webrip",
        release_group="YTS",
        downloads=500000,
        metadata={"year": 2008},
    )

    ranked = ranker.rank_results([popular_mismatch, exact], query)
    assert ranked[0].provider_file_id == "1"
    assert ranked[0].match_score > ranked[1].match_score
    assert ranked[0].score_breakdown is not None
    assert ranked[0].score_breakdown.verified_compatibility is True
    assert "FPS exact" in ranked[0].score_breakdown.explanation


def test_ranking_normalizes_when_fps_and_resolution_missing(test_settings: Settings) -> None:
    ranker = RankingService(test_settings)
    query = SubtitleSearchQuery(query="Interstellar", languages=["fa"], release_year=2014)

    subdl_res = SubtitleResult(
        provider="subdl",
        provider_file_id="sd-1",
        title="Interstellar",
        language="fa",
        release_name="Interstellar.2014.BluRay",
        fps=None,
        resolution=None,
        metadata={"year": 2014},
    )
    scored = ranker.score_result(subdl_res, query)
    assert scored.fps is None  # Must not invent missing metadata
    assert scored.match_score >= 70.0
    assert scored.score_breakdown is not None
    assert "Estimated" in scored.score_breakdown.explanation


def test_rank_by_language_separates_fa_and_en(test_settings: Settings) -> None:
    ranker = RankingService(test_settings)
    query = SubtitleSearchQuery(query="Inception", languages=["fa", "en"])
    items = [
        SubtitleResult(
            provider="subdl",
            provider_file_id="fa1",
            title="Inception",
            language="fa",
            release_name="Inception.2010.1080p",
        ),
        SubtitleResult(
            provider="opensubtitles",
            provider_file_id="en1",
            title="Inception",
            language="en",
            release_name="Inception.2010.1080p",
        ),
    ]
    grouped = ranker.rank_by_language(items, query)
    assert set(grouped.keys()) == {"fa", "en"}
    assert len(grouped["fa"]) == 1
    assert len(grouped["en"]) == 1

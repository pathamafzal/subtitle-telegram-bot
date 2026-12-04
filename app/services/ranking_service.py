"""Configurable subtitle ranking engine with transparent explanations."""

from __future__ import annotations

import re
from collections import defaultdict

from app.core.config import Settings
from app.schemas.subtitle import ScoreBreakdown, SubtitleResult, SubtitleSearchQuery

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_SOURCE_SYNONYMS: dict[str, str] = {
    "bluray": "bluray",
    "bdrip": "bluray",
    "brrip": "bluray",
    "remux": "bluray",
    "webdl": "web",
    "webrip": "web",
    "web": "web",
    "hdtv": "hdtv",
    "dvdrip": "dvd",
    "hdrip": "hdrip",
}


def _tokenize(text: str | None) -> set[str]:
    if not text:
        return set()
    return {t for t in _TOKEN_SPLIT_RE.split(text.lower()) if len(t) >= 2}


class RankingService:
    """Scores and ranks subtitle results without fabricating missing metadata."""

    def __init__(
        self,
        settings: Settings,
        *,
        provider_reliabilities: dict[str, float] | None = None,
    ) -> None:
        self.w_release = settings.rank_weight_release_name
        self.w_fps = settings.rank_weight_fps
        self.w_res_src = settings.rank_weight_resolution_source
        self.w_media_id = settings.rank_weight_media_id
        self.w_meta = settings.rank_weight_metadata_quality
        self.w_provider = settings.rank_weight_provider_reliability
        self.provider_reliabilities = provider_reliabilities or {
            "opensubtitles": 0.92,
            "subdl": 0.88,
        }

    def score_result(self, result: SubtitleResult, query: SubtitleSearchQuery) -> SubtitleResult:
        """Compute normalized 0..100 compatibility score and human-readable explanation."""
        earned = 0.0
        available = 0.0
        verified_parts: list[str] = []
        estimated_parts: list[str] = []

        # 1. Release name compatibility (30)
        rel_score = 0.0
        if query.release_name:
            available += self.w_release
            q_tokens = _tokenize(query.release_name)
            r_tokens = _tokenize(result.release_name)
            if result.metadata.get("moviehash_match"):
                rel_score = self.w_release
                verified_parts.append("exact moviehash match")
            elif q_tokens and r_tokens:
                overlap = len(q_tokens & r_tokens) / len(q_tokens)
                if (
                    query.release_group
                    and result.release_group
                    and query.release_group.lower() == result.release_group.lower()
                ):
                    overlap = min(1.0, overlap + 0.2)
                rel_score = self.w_release * overlap
                if overlap >= 0.7:
                    verified_parts.append("strong release match")
                else:
                    estimated_parts.append(f"partial release match ({int(overlap * 100)}%)")
            earned += rel_score
        else:
            # Query only provided a title: evaluate title overlap as estimated compatibility
            q_tokens = _tokenize(query.query)
            r_tokens = _tokenize(result.title) | _tokenize(result.release_name)
            if q_tokens and r_tokens:
                available += self.w_release
                overlap = len(q_tokens & r_tokens) / len(q_tokens)
                # Cap title-only match slightly below exact release match
                rel_score = self.w_release * min(0.9, overlap)
                earned += rel_score
                estimated_parts.append(f"title match ({int(overlap * 100)}%)")

        # 2. FPS compatibility (20) — only scored when both sides report real FPS
        fps_score = 0.0
        if query.fps is not None and result.fps is not None:
            available += self.w_fps
            diff = abs(query.fps - result.fps)
            if diff <= 0.05:
                fps_score = self.w_fps
                verified_parts.append(f"FPS exact ({result.fps:g})")
            elif diff <= 0.15:
                fps_score = self.w_fps * 0.75
                verified_parts.append(f"FPS close ({result.fps:g})")
            else:
                fps_score = 0.0
                estimated_parts.append(f"FPS mismatch ({result.fps:g} vs {query.fps:g})")
            earned += fps_score

        # 3. Resolution & Source compatibility (15)
        res_src_score = 0.0
        if query.resolution or query.source_type:
            sub_available = 0.0
            sub_earned = 0.0
            if query.resolution:
                sub_available += self.w_res_src * 0.5
                if result.resolution:
                    if result.resolution.lower() == query.resolution.lower():
                        sub_earned += self.w_res_src * 0.5
                        verified_parts.append(f"resolution {result.resolution}")
                    else:
                        estimated_parts.append(f"resolution differs ({result.resolution})")
            if query.source_type:
                sub_available += self.w_res_src * 0.5
                q_src = _SOURCE_SYNONYMS.get(query.source_type.lower(), query.source_type.lower())
                r_src = (
                    _SOURCE_SYNONYMS.get(result.source_type.lower(), result.source_type.lower())
                    if result.source_type
                    else None
                )
                if r_src:
                    if r_src == q_src:
                        sub_earned += self.w_res_src * 0.5
                        verified_parts.append(f"source {result.source_type}")
                    else:
                        estimated_parts.append(f"source differs ({result.source_type})")
            if sub_available > 0:
                available += sub_available
                earned += sub_earned
                res_src_score = sub_earned

        # 4. Media identifier compatibility (15)
        media_id_score = 0.0
        if query.imdb_id or query.season is not None or query.release_year is not None:
            available += self.w_media_id
            pts = 0.0
            checks = 0
            if query.imdb_id:
                checks += 1
                if result.media_id and result.media_id.lower() == query.imdb_id.lower():
                    pts += 1.0
                    verified_parts.append("IMDb ID match")
            if query.season is not None and query.episode is not None:
                checks += 1
                meta_s = result.metadata.get("season_number")
                meta_e = result.metadata.get("episode_number")
                ep_tag = f"s{query.season:02d}e{query.episode:02d}"
                if (meta_s == query.season and meta_e == query.episode) or (
                    ep_tag in result.release_name.lower()
                ):
                    pts += 1.0
                    verified_parts.append(f"S{query.season:02d}E{query.episode:02d} match")
            if query.release_year is not None:
                checks += 1
                meta_year = result.metadata.get("year")
                if (
                    meta_year == query.release_year
                    or str(query.release_year) in result.release_name
                ):
                    pts += 1.0
                    verified_parts.append(f"year {query.release_year}")
            if checks > 0:
                media_id_score = self.w_media_id * (pts / checks)
                earned += media_id_score

        # 5. Metadata quality (10) — does NOT treat popularity/downloads as sync proof
        available += self.w_meta
        meta_quality = 0.0
        if result.release_name and result.release_name != result.title:
            meta_quality += 0.35
        if result.resolution or result.source_type:
            meta_quality += 0.25
        if result.fps is not None:
            meta_quality += 0.20
        if result.metadata.get("from_trusted"):
            meta_quality += 0.20
            verified_parts.append("trusted uploader")
        if result.metadata.get("machine_translated"):
            meta_quality = max(0.0, meta_quality - 0.30)
            estimated_parts.append("machine translated")
        elif result.metadata.get("ai_translated"):
            meta_quality = max(0.0, meta_quality - 0.10)
            estimated_parts.append("AI translated")
        meta_score = self.w_meta * min(1.0, meta_quality)
        earned += meta_score

        # 6. Provider reliability (10)
        available += self.w_provider
        reliability = self.provider_reliabilities.get(result.provider, 0.80)
        provider_score = self.w_provider * reliability
        earned += provider_score

        normalized_score = (
            round(min(100.0, max(0.0, (earned / available) * 100.0)), 1) if available > 0 else 0.0
        )
        is_verified = len(verified_parts) > 0 and not any("mismatch" in p for p in estimated_parts)

        explanation_segments: list[str] = []
        if verified_parts:
            explanation_segments.append("Verified: " + ", ".join(verified_parts))
        if estimated_parts:
            explanation_segments.append("Estimated: " + ", ".join(estimated_parts))
        if not explanation_segments:
            explanation_segments.append("Estimated: general metadata match")

        breakdown = ScoreBreakdown(
            release_name_score=round(rel_score, 2),
            fps_score=round(fps_score, 2),
            resolution_source_score=round(res_src_score, 2),
            media_id_score=round(media_id_score, 2),
            metadata_quality_score=round(meta_score, 2),
            provider_reliability_score=round(provider_score, 2),
            available_weight_total=round(available, 2),
            verified_compatibility=is_verified,
            explanation=" | ".join(explanation_segments),
        )

        return result.model_copy(
            update={
                "match_score": normalized_score,
                "score_breakdown": breakdown,
            }
        )

    def rank_results(
        self, results: list[SubtitleResult], query: SubtitleSearchQuery
    ) -> list[SubtitleResult]:
        """Score and sort results descending by compatibility."""
        scored = [self.score_result(item, query) for item in results]
        scored.sort(
            key=lambda r: (
                r.match_score,
                bool(r.score_breakdown and r.score_breakdown.verified_compatibility),
                1 if r.fps is not None else 0,
                r.rating or 0.0,
            ),
            reverse=True,
        )
        return scored

    def rank_by_language(
        self, results: list[SubtitleResult], query: SubtitleSearchQuery
    ) -> dict[str, list[SubtitleResult]]:
        """Rank Persian and English subtitles separately."""
        grouped: dict[str, list[SubtitleResult]] = defaultdict(list)
        for item in results:
            grouped[item.language].append(item)

        ranked: dict[str, list[SubtitleResult]] = {}
        for lang, items in grouped.items():
            ranked[lang] = self.rank_results(items, query)
        return ranked

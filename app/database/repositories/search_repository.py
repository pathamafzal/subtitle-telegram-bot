"""Search and subtitle result persistence repository."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import Search, SubtitleResultRecord


class SearchRepository:
    """Data access methods for Search and SubtitleResultRecord entities."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_search(
        self,
        *,
        user_id: int,
        media_id: int | None,
        raw_query: str,
        normalized_query: str,
        parsed_metadata: dict[str, Any],
        selected_language: str | None,
        results_count: int,
        cache_hit: bool,
        latency_ms: int,
        status: str,
    ) -> Search:
        search = Search(
            user_id=user_id,
            media_id=media_id,
            raw_query=raw_query,
            normalized_query=normalized_query,
            parsed_metadata=parsed_metadata,
            selected_language=selected_language,
            results_count=results_count,
            cache_hit=cache_hit,
            latency_ms=latency_ms,
            status=status,
        )
        self.session.add(search)
        await self.session.flush()
        return search

    async def save_subtitle_results(
        self,
        *,
        search_id: int,
        records: list[dict[str, Any]],
    ) -> list[SubtitleResultRecord]:
        created: list[SubtitleResultRecord] = []
        for item in records:
            rec = SubtitleResultRecord(
                search_id=search_id,
                provider_id=item.get("provider_id"),
                provider_name=item["provider_name"],
                provider_file_id=item["provider_file_id"],
                media_external_id=item.get("media_external_id"),
                title=item["title"],
                language=item["language"],
                release_name=item["release_name"],
                file_format=item.get("file_format", "srt"),
                fps=item.get("fps"),
                resolution=item.get("resolution"),
                downloads_count=item.get("downloads_count", 0),
                rating=item.get("rating"),
                match_score=item.get("match_score", 0.0),
                score_breakdown=item.get("score_breakdown", {}),
                metadata_json=item.get("metadata_json", {}),
            )
            self.session.add(rec)
            created.append(rec)
        await self.session.flush()
        return created

    async def count_searches(self) -> int:
        stmt = select(func.count(Search.id))
        return int(await self.session.scalar(stmt) or 0)

    async def get_user_recent_searches(self, user_id: int, *, limit: int = 10) -> list[Search]:
        stmt = (
            select(Search)
            .where(Search.user_id == user_id)
            .order_by(Search.created_at.desc())
            .limit(limit)
        )
        result = await self.session.scalars(stmt)
        return list(result.all())

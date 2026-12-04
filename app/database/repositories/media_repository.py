"""Media repository for normalized movie/series metadata."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.base import utcnow
from app.database.models import Media


class MediaRepository:
    """Data access methods for Media entities."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_imdb_id(self, imdb_id: str) -> Media | None:
        stmt = select(Media).where(Media.imdb_id == imdb_id)
        return await self.session.scalar(stmt)

    async def get_by_title_type_year(
        self, title: str, media_type: str, release_year: int | None
    ) -> Media | None:
        stmt = select(Media).where(
            Media.title == title,
            Media.media_type == media_type,
            Media.release_year == release_year,
        )
        return await self.session.scalar(stmt)

    async def upsert_media(
        self,
        *,
        title: str,
        media_type: str = "unknown",
        release_year: int | None = None,
        imdb_id: str | None = None,
        tmdb_id: int | None = None,
        metadata_json: dict[str, Any] | None = None,
    ) -> Media:
        media: Media | None = None
        if imdb_id:
            media = await self.get_by_imdb_id(imdb_id)
        if media is None:
            media = await self.get_by_title_type_year(title, media_type, release_year)

        if media is None:
            media = Media(
                title=title,
                media_type=media_type,
                release_year=release_year,
                imdb_id=imdb_id,
                tmdb_id=tmdb_id,
                metadata_json=metadata_json or {},
            )
            self.session.add(media)
            await self.session.flush()
            return media

        media.title = title
        if media_type != "unknown":
            media.media_type = media_type
        if release_year is not None:
            media.release_year = release_year
        if tmdb_id is not None:
            media.tmdb_id = tmdb_id
        if metadata_json:
            merged = dict(media.metadata_json or {})
            merged.update(metadata_json)
            media.metadata_json = merged
        media.updated_at = utcnow()
        await self.session.flush()
        return media

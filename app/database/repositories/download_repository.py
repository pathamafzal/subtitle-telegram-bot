"""Download history repository with strict user isolation."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import Download


class DownloadRepository:
    """Data access methods for Download records."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_download(
        self,
        *,
        user_id: int,
        subtitle_result_id: int | None,
        provider_name: str,
        provider_file_id: str,
        language: str,
        file_name: str,
        file_format: str,
        file_size_bytes: int,
        status: str = "completed",
        error_message: str | None = None,
    ) -> Download:
        download = Download(
            user_id=user_id,
            subtitle_result_id=subtitle_result_id,
            provider_name=provider_name,
            provider_file_id=provider_file_id,
            language=language,
            file_name=file_name,
            file_format=file_format,
            file_size_bytes=file_size_bytes,
            status=status,
            error_message=error_message,
        )
        self.session.add(download)
        await self.session.flush()
        return download

    async def get_user_download_by_id(self, *, download_id: int, user_id: int) -> Download | None:
        """Fetch a download strictly scoped to the owning internal user_id."""
        stmt = select(Download).where(
            Download.id == download_id,
            Download.user_id == user_id,
        )
        return await self.session.scalar(stmt)

    async def get_user_downloads(self, user_id: int, *, limit: int = 10) -> list[Download]:
        """List recent downloads strictly scoped to the owning internal user_id."""
        stmt = (
            select(Download)
            .where(Download.user_id == user_id)
            .order_by(Download.created_at.desc())
            .limit(limit)
        )
        result = await self.session.scalars(stmt)
        return list(result.all())

    async def count_downloads(self, *, status: str | None = None) -> int:
        stmt = select(func.count(Download.id))
        if status is not None:
            stmt = stmt.where(Download.status == status)
        return int(await self.session.scalar(stmt) or 0)

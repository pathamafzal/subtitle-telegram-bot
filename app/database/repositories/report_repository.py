"""Error and diagnostic report repository."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import Report


class ReportRepository:
    """Data access methods for Report entities."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_report(
        self,
        *,
        category: str,
        message: str,
        severity: str = "error",
        user_id: int | None = None,
        provider_name: str | None = None,
        details_json: dict[str, Any] | None = None,
    ) -> Report:
        report = Report(
            user_id=user_id,
            category=category,
            severity=severity,
            provider_name=provider_name,
            message=message,
            details_json=details_json or {},
        )
        self.session.add(report)
        await self.session.flush()
        return report

    async def get_recent_reports(self, *, limit: int = 15) -> list[Report]:
        stmt = select(Report).order_by(Report.created_at.desc()).limit(limit)
        result = await self.session.scalars(stmt)
        return list(result.all())

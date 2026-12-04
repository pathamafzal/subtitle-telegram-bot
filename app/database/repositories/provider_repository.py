"""Provider status and daily usage tracking repository."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.base import utcnow
from app.database.models import Provider, ProviderUsage


class ProviderRepository:
    """Data access methods for Provider and ProviderUsage entities."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_name(self, name: str) -> Provider | None:
        stmt = select(Provider).where(Provider.name == name)
        return await self.session.scalar(stmt)

    async def get_or_create(self, name: str, *, priority: int = 100) -> Provider:
        provider = await self.get_by_name(name)
        if provider is None:
            provider = Provider(
                name=name,
                enabled=True,
                priority=priority,
                health_status="healthy",
            )
            self.session.add(provider)
            await self.session.flush()
        return provider

    async def list_all(self) -> list[Provider]:
        stmt = select(Provider).order_by(Provider.priority.asc(), Provider.name.asc())
        result = await self.session.scalars(stmt)
        return list(result.all())

    async def set_enabled(self, name: str, enabled: bool) -> Provider | None:
        provider = await self.get_by_name(name)
        if provider is None:
            return None
        provider.enabled = enabled
        provider.health_status = "healthy" if enabled else "disabled"
        provider.updated_at = utcnow()
        await self.session.flush()
        return provider

    async def update_health(
        self,
        name: str,
        *,
        health_status: str,
        last_error: str | None = None,
    ) -> Provider:
        provider = await self.get_or_create(name)
        provider.health_status = health_status
        provider.last_error = last_error
        provider.last_checked_at = utcnow()
        provider.updated_at = utcnow()
        await self.session.flush()
        return provider

    async def record_usage(
        self,
        *,
        provider_name: str,
        usage_date: date,
        search_requests: int = 0,
        download_requests: int = 0,
        error_count: int = 0,
        latency_ms: int = 0,
        quota_remaining: int | None = None,
    ) -> ProviderUsage:
        provider = await self.get_or_create(provider_name)
        stmt = select(ProviderUsage).where(
            ProviderUsage.provider_id == provider.id,
            ProviderUsage.usage_date == usage_date,
        )
        usage = await self.session.scalar(stmt)
        if usage is None:
            usage = ProviderUsage(
                provider_id=provider.id,
                usage_date=usage_date,
                search_requests=0,
                download_requests=0,
                error_count=0,
                total_latency_ms=0,
            )
            self.session.add(usage)

        usage.search_requests += search_requests
        usage.download_requests += download_requests
        usage.error_count += error_count
        usage.total_latency_ms += latency_ms
        if quota_remaining is not None:
            usage.quota_remaining = quota_remaining
        usage.updated_at = utcnow()
        await self.session.flush()
        return usage

    async def get_usage_for_date(self, usage_date: date) -> list[tuple[Provider, ProviderUsage]]:
        stmt = (
            select(Provider, ProviderUsage)
            .join(ProviderUsage, ProviderUsage.provider_id == Provider.id)
            .where(ProviderUsage.usage_date == usage_date)
            .order_by(Provider.priority.asc(), Provider.name.asc())
        )
        rows = await self.session.execute(stmt)
        return [(row[0], row[1]) for row in rows.all()]

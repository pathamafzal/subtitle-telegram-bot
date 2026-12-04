"""Provider registry for managing active subtitle providers."""

from __future__ import annotations

import asyncio

from app.providers.base import BaseProvider
from app.schemas.subtitle import ProviderHealthStatus


class ProviderRegistry:
    """Central registry for subtitle provider adapters."""

    def __init__(self, providers: list[BaseProvider] | None = None) -> None:
        self._providers: dict[str, BaseProvider] = {}
        for provider in providers or []:
            self.register(provider)

    def register(self, provider: BaseProvider) -> None:
        self._providers[provider.name] = provider

    def get(self, name: str) -> BaseProvider | None:
        return self._providers.get(name)

    def all_providers(self) -> list[BaseProvider]:
        return list(self._providers.values())

    def active_providers(self) -> list[BaseProvider]:
        """Return providers that are enabled and configured."""
        return [p for p in self._providers.values() if p.enabled and p.is_configured]

    def set_enabled(self, name: str, enabled: bool) -> bool:
        provider = self._providers.get(name)
        if provider is None:
            return False
        provider.enabled = enabled
        if enabled:
            provider.circuit_breaker.record_success()
        return True

    async def check_all_health(self) -> list[ProviderHealthStatus]:
        """Run provider health checks concurrently."""
        providers = self.all_providers()
        if not providers:
            return []
        return list(await asyncio.gather(*(p.health_check() for p in providers)))

    async def close_all(self) -> None:
        """Close HTTP clients of all registered providers."""
        await asyncio.gather(*(p.close() for p in self._providers.values()))

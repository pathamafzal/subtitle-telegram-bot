"""Abstract subtitle provider interface with resilience primitives."""

from __future__ import annotations

import asyncio
import random
import re
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from enum import StrEnum
from typing import TypeVar

import httpx

from app.core.exceptions import (
    ProviderCircuitOpenError,
    ProviderError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    SSRFError,
)
from app.core.logging import get_logger, provider_var
from app.core.security import validate_download_url
from app.schemas.subtitle import (
    DownloadedSubtitle,
    ProviderHealthStatus,
    SubtitleResult,
    SubtitleSearchQuery,
)

T = TypeVar("T")
logger = get_logger(__name__)

_RESOLUTION_RE = re.compile(r"\b(2160p|4k|1080p|720p|480p|360p)\b", re.IGNORECASE)
_SOURCE_RE = re.compile(
    r"\b(blu-?ray|bdrip|brrip|web-?dl|webrip|hdtv|dvdrip|hdrip|remux|cam|ts)\b",
    re.IGNORECASE,
)
_CODEC_RE = re.compile(r"\b(x265|h\.?265|hevc|x264|h\.?264|avc|xvid|av1)\b", re.IGNORECASE)
_GROUP_RE = re.compile(r"-([A-Za-z0-9]{2,20})(?:\.[a-z0-9]{2,4})?$")


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """In-memory per-provider circuit breaker."""

    def __init__(self, *, failure_threshold: int = 5, recovery_seconds: int = 60) -> None:
        self.failure_threshold = max(1, failure_threshold)
        self.recovery_seconds = max(5, recovery_seconds)
        self.state = CircuitState.CLOSED
        self.consecutive_failures = 0
        self.opened_at: float | None = None
        self.last_error: str | None = None

    def allow_request(self) -> bool:
        if self.state == CircuitState.CLOSED:
            return True
        if self.state == CircuitState.OPEN:
            assert self.opened_at is not None
            elapsed = time.monotonic() - self.opened_at
            if elapsed >= self.recovery_seconds:
                self.state = CircuitState.HALF_OPEN
                return True
            return False
        # HALF_OPEN allows a single probe
        return True

    def remaining_open_seconds(self) -> float:
        if self.state != CircuitState.OPEN or self.opened_at is None:
            return 0.0
        return max(0.0, self.recovery_seconds - (time.monotonic() - self.opened_at))

    def record_success(self) -> None:
        self.state = CircuitState.CLOSED
        self.consecutive_failures = 0
        self.opened_at = None
        self.last_error = None

    def record_failure(self, error_message: str) -> None:
        self.consecutive_failures += 1
        self.last_error = error_message
        if self.state == CircuitState.HALF_OPEN or (
            self.consecutive_failures >= self.failure_threshold
        ):
            self.state = CircuitState.OPEN
            self.opened_at = time.monotonic()


def extract_release_attributes(release_name: str | None) -> dict[str, str | None]:
    """Extract resolution, source type, codec, and release group from a release string."""
    if not release_name:
        return {"resolution": None, "source_type": None, "codec": None, "release_group": None}

    res_match = _RESOLUTION_RE.search(release_name)
    src_match = _SOURCE_RE.search(release_name)
    cod_match = _CODEC_RE.search(release_name)
    grp_match = _GROUP_RE.search(release_name.strip())

    resolution = res_match.group(1).lower() if res_match else None
    if resolution == "4k":
        resolution = "2160p"

    source_type = src_match.group(1).lower().replace("-", "") if src_match else None
    codec = cod_match.group(1).lower().replace(".", "") if cod_match else None
    release_group = grp_match.group(1) if grp_match else None

    return {
        "resolution": resolution,
        "source_type": source_type,
        "codec": codec,
        "release_group": release_group,
    }


class BaseProvider(ABC):
    """Common asynchronous provider interface with retries, timeout, concurrency & circuit."""

    name: str = "base"
    reliability_score: float = 0.85

    def __init__(
        self,
        *,
        enabled: bool = True,
        timeout_seconds: float = 15.0,
        max_concurrency: int = 4,
        max_retries: int = 2,
        retry_base_delay: float = 0.5,
        circuit_failure_threshold: int = 5,
        circuit_recovery_seconds: int = 60,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.enabled = enabled
        self.timeout_seconds = timeout_seconds
        self.max_concurrency = max(1, max_concurrency)
        self.max_retries = max(0, max_retries)
        self.retry_base_delay = retry_base_delay
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self._owns_client = http_client is None
        self._client = http_client
        self.circuit_breaker = CircuitBreaker(
            failure_threshold=circuit_failure_threshold,
            recovery_seconds=circuit_recovery_seconds,
        )
        self.last_quota_remaining: int | None = None
        self.last_quota_limit: int | None = None
        self.last_checked_at: datetime | None = None

    @property
    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if required credentials/configuration are present."""

    @asynccontextmanager
    async def _open_download_stream(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        allowed_hosts: frozenset[str],
        headers: dict[str, str] | None = None,
    ) -> AsyncIterator[httpx.Response]:
        """Validate each download destination before sending its request."""
        request = client.build_request("GET", url, headers=headers)
        for _ in range(6):
            validate_download_url(str(request.url), allowed_hosts=allowed_hosts)
            response = await client.send(request, stream=True, follow_redirects=False)
            try:
                next_request = response.next_request
                if next_request is None:
                    yield response
                    return

                current_origin = (request.url.scheme, request.url.host, request.url.port)
                next_url = next_request.url
                next_origin = (next_url.scheme, next_url.host, next_url.port)
                if current_origin != next_origin:
                    next_request.headers.pop("Authorization", None)
                request = next_request
            finally:
                await response.aclose()
        raise SSRFError("Too many redirects while downloading a subtitle")

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_seconds),
                follow_redirects=True,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        """Close owned HTTP client."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def execute_with_resilience(
        self,
        operation_name: str,
        fn: Callable[[], Awaitable[T]],
    ) -> T:
        """Run a provider call under concurrency limit, timeout, retry, and circuit breaker."""
        if not self.enabled:
            raise ProviderUnavailableError(
                f"Provider '{self.name}' is disabled",
                provider_name=self.name,
            )
        if not self.is_configured:
            raise ProviderUnavailableError(
                f"Provider '{self.name}' is not configured (missing API key)",
                provider_name=self.name,
            )
        if not self.circuit_breaker.allow_request():
            raise ProviderCircuitOpenError(self.name, self.circuit_breaker.remaining_open_seconds())

        token = provider_var.set(self.name)
        try:
            async with self._semaphore:
                last_exc: Exception | None = None
                for attempt in range(self.max_retries + 1):
                    try:
                        async with asyncio.timeout(self.timeout_seconds):
                            result = await fn()
                        self.circuit_breaker.record_success()
                        return result
                    except TimeoutError as exc:
                        last_exc = ProviderTimeoutError(self.name, self.timeout_seconds)
                        logger.warning(
                            "Provider %s %s timed out (attempt %d/%d)",
                            self.name,
                            operation_name,
                            attempt + 1,
                            self.max_retries + 1,
                        )
                        if attempt >= self.max_retries:
                            self.circuit_breaker.record_failure(str(last_exc))
                            raise last_exc from exc
                    except httpx.TimeoutException as exc:
                        last_exc = ProviderTimeoutError(self.name, self.timeout_seconds)
                        if attempt >= self.max_retries:
                            self.circuit_breaker.record_failure(str(last_exc))
                            raise last_exc from exc
                    except httpx.RequestError as exc:
                        last_exc = ProviderError(
                            f"Network error calling {self.name}: {exc}",
                            provider_name=self.name,
                            retryable=True,
                        )
                        if attempt >= self.max_retries:
                            self.circuit_breaker.record_failure(str(last_exc))
                            raise last_exc from exc
                    except ProviderError as exc:
                        last_exc = exc
                        if not exc.retryable or attempt >= self.max_retries:
                            if exc.retryable or (exc.status_code and exc.status_code >= 500):
                                self.circuit_breaker.record_failure(exc.message)
                            raise
                    # Exponential backoff with jitter (non-crypto RNG is fine for jitter)
                    delay = self.retry_base_delay * (2**attempt) + random.uniform(0.05, 0.25)  # noqa: S311
                    await asyncio.sleep(delay)

                assert last_exc is not None
                raise last_exc
        finally:
            provider_var.reset(token)

    def build_health_snapshot(
        self,
        *,
        healthy: bool,
        latency_ms: int | None = None,
        error: str | None = None,
    ) -> ProviderHealthStatus:
        """Create standardized ProviderHealthStatus snapshot."""
        now = datetime.now(UTC)
        self.last_checked_at = now
        return ProviderHealthStatus(
            provider=self.name,
            enabled=self.enabled,
            configured=self.is_configured,
            healthy=healthy and self.enabled and self.is_configured,
            circuit_state=self.circuit_breaker.state.value,
            consecutive_failures=self.circuit_breaker.consecutive_failures,
            last_error=error or self.circuit_breaker.last_error,
            latency_ms=latency_ms,
            quota_remaining=self.last_quota_remaining,
            quota_limit=self.last_quota_limit,
            checked_at=now,
        )

    @abstractmethod
    async def search(self, query: SubtitleSearchQuery) -> list[SubtitleResult]:
        """Search provider for subtitles matching query."""

    @abstractmethod
    async def download(self, result: SubtitleResult) -> DownloadedSubtitle:
        """Download subtitle content for a previously returned SubtitleResult."""

    @abstractmethod
    async def health_check(self) -> ProviderHealthStatus:
        """Verify provider connectivity and authentication without heavy quota usage."""

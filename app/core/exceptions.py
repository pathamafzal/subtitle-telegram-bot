"""Application exception hierarchy."""

from __future__ import annotations


class SubtitleBotError(Exception):
    """Base exception for all domain and infrastructure errors."""

    def __init__(self, message: str, *, user_message: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.user_message = user_message or message


class ConfigurationError(SubtitleBotError):
    """Raised when required configuration is missing or invalid."""


class ProviderError(SubtitleBotError):
    """Base error raised by subtitle provider adapters."""

    def __init__(
        self,
        message: str,
        *,
        provider_name: str,
        status_code: int | None = None,
        retryable: bool = False,
        user_message: str | None = None,
    ) -> None:
        super().__init__(message, user_message=user_message)
        self.provider_name = provider_name
        self.status_code = status_code
        self.retryable = retryable


class ProviderTimeoutError(ProviderError):
    """Raised when a provider request times out."""

    def __init__(self, provider_name: str, timeout_seconds: float) -> None:
        super().__init__(
            f"Provider '{provider_name}' timed out after {timeout_seconds:.1f}s",
            provider_name=provider_name,
            retryable=True,
            user_message=f"{provider_name} took too long to respond.",
        )


class ProviderAuthError(ProviderError):
    """Raised on authentication or missing API key errors."""

    def __init__(self, provider_name: str, message: str = "Authentication failed") -> None:
        super().__init__(
            f"Provider '{provider_name}' auth error: {message}",
            provider_name=provider_name,
            status_code=401,
            retryable=False,
            user_message=f"{provider_name} authentication is not configured or rejected.",
        )


class ProviderRateLimitError(ProviderError):
    """Raised when a provider returns HTTP 429 or hits local rate protection."""

    def __init__(
        self,
        provider_name: str,
        retry_after: float | None = None,
        message: str = "Rate limit exceeded",
    ) -> None:
        super().__init__(
            f"Provider '{provider_name}' rate limit: {message}",
            provider_name=provider_name,
            status_code=429,
            retryable=True,
            user_message=f"{provider_name} is temporarily rate-limited. Please try again soon.",
        )
        self.retry_after = retry_after


class ProviderQuotaExceededError(ProviderError):
    """Raised when daily/monthly provider quota is exhausted."""

    def __init__(self, provider_name: str, message: str = "Daily quota exceeded") -> None:
        super().__init__(
            f"Provider '{provider_name}' quota exceeded: {message}",
            provider_name=provider_name,
            status_code=406,
            retryable=False,
            user_message=f"{provider_name} daily download quota has been reached.",
        )


class ProviderCircuitOpenError(ProviderError):
    """Raised when a provider's circuit breaker is open."""

    def __init__(self, provider_name: str, retry_after: float) -> None:
        super().__init__(
            f"Provider '{provider_name}' circuit is open (retry in {retry_after:.0f}s)",
            provider_name=provider_name,
            retryable=False,
            user_message=f"{provider_name} is temporarily disabled due to repeated failures.",
        )
        self.retry_after = retry_after


class ProviderUnavailableError(ProviderError):
    """Raised when a provider is disabled or unreachable."""


class AllProvidersFailedError(SubtitleBotError):
    """Raised when every enabled provider fails to serve a search request."""


class ValidationError(SubtitleBotError):
    """Raised when user input or downloaded content fails validation."""


class SecurityError(SubtitleBotError):
    """Raised on security policy violations."""


class SSRFError(SecurityError):
    """Raised when a URL points to a disallowed or internal network target."""


class ArchiveSecurityError(SecurityError):
    """Raised on unsafe archive contents such as Zip Slip or archive bombs."""


class InvalidSubtitleError(ValidationError):
    """Raised when downloaded file content is not a valid subtitle."""


class EpisodeNotFoundError(InvalidSubtitleError):
    """Raised when the requested episode cannot be identified in a subtitle archive."""


class FileTooLargeError(ValidationError):
    """Raised when a downloaded or extracted file exceeds configured limits."""


class RateLimitExceededError(SubtitleBotError):
    """Raised when a user or global rate limit is exceeded."""

    def __init__(self, message: str, *, retry_after: float = 60.0) -> None:
        super().__init__(
            message,
            user_message=(
                f"You are sending requests too fast. Please wait {int(retry_after)} seconds."
            ),
        )
        self.retry_after = retry_after


class CallbackExpiredError(SubtitleBotError):
    """Raised when an inline keyboard callback token has expired or is invalid."""


class UnauthorizedAdminError(SecurityError):
    """Raised when a non-admin attempts to invoke an admin command."""


class DeliveryError(SubtitleBotError):
    """Raised when Telegram delivery fails."""

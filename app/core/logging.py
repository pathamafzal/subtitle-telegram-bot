"""Structured logging configuration with context correlation and secret redaction."""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

correlation_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "correlation_id", default=None
)
user_id_var: contextvars.ContextVar[int | None] = contextvars.ContextVar("user_id", default=None)
provider_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("provider", default=None)

_HEADER_SECRET_PATTERN = re.compile(
    r"(?i)(authorization|api-key|x-api-key|bearer)\s*[:=]?\s*([A-Za-z0-9._\-]{8,})"
)
_QUERY_SECRET_PATTERN = re.compile(r"(?i)(api_key|token|password|secret)=([^&\s]+)")
_TELEGRAM_TOKEN_PATTERN = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{25,}\b")


class SecretRedactionFilter(logging.Filter):
    """Scrubs configured secrets and common token patterns from log messages."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        super().__init__()
        self._secrets = [s for s in (secrets or []) if s]

    def update_secrets(self, secrets: list[str]) -> None:
        self._secrets = [s for s in secrets if s]

    def _redact(self, text: str) -> str:
        redacted = text
        for secret in self._secrets:
            if secret in redacted:
                redacted = redacted.replace(secret, "[REDACTED]")
        redacted = _HEADER_SECRET_PATTERN.sub(r"\1 [REDACTED]", redacted)
        redacted = _QUERY_SECRET_PATTERN.sub(r"\1=[REDACTED]", redacted)
        redacted = _TELEGRAM_TOKEN_PATTERN.sub("[REDACTED_BOT_TOKEN]", redacted)
        return redacted

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self._redact(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: self._redact(v) if isinstance(v, str) else v for k, v in record.args.items()
                }
        return True


class JsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON with contextual fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        cid = correlation_id_var.get()
        uid = user_id_var.get()
        prov = provider_var.get()
        if cid is not None:
            payload["correlation_id"] = cid
        if uid is not None:
            payload["user_id"] = uid
        if prov is not None:
            payload["provider"] = prov

        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            for key, value in extra_fields.items():
                if key not in payload:
                    payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


class ConsoleFormatter(logging.Formatter):
    """Human-readable formatter for local development."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        cid = correlation_id_var.get()
        prefix = f"[{cid[:8]}] " if cid else ""
        base = f"{ts} | {record.levelname:<7} | {record.name} | {prefix}{record.getMessage()}"
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base


_redaction_filter = SecretRedactionFilter()


def configure_logging(
    *,
    level: str = "INFO",
    json_format: bool = True,
    secrets: list[str] | None = None,
) -> None:
    """Configure root logging with structured formatting and secret redaction."""
    if secrets is not None:
        _redaction_filter.update_secrets(secrets)

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_format else ConsoleFormatter())
    handler.addFilter(_redaction_filter)
    root.addHandler(handler)

    # Quiet noisy third-party loggers unless warning+
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """Get module logger."""
    return logging.getLogger(name)

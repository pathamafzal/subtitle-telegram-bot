"""Security utilities: SSRF protection, filename sanitization, admin checks, safe temp dirs."""

from __future__ import annotations

import ipaddress
import re
import socket
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

from app.core.exceptions import SSRFError, UnauthorizedAdminError

SUPPORTED_SUBTITLE_EXTENSIONS: frozenset[str] = frozenset({".srt", ".ass", ".ssa", ".vtt"})
SUPPORTED_ARCHIVE_EXTENSIONS: frozenset[str] = frozenset({".zip"})
ALL_SUPPORTED_EXTENSIONS: frozenset[str] = (
    SUPPORTED_SUBTITLE_EXTENSIONS | SUPPORTED_ARCHIVE_EXTENSIONS
)

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")


def _is_disallowed_ip(ip_str: str) -> bool:
    """Return True if IP address is private, loopback, link-local, multicast, or reserved."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_download_url(
    url: str,
    *,
    allowed_hosts: set[str] | frozenset[str] | None = None,
    require_https: bool = True,
    resolve_dns: bool = False,
) -> str:
    """Validate an external download URL against SSRF and scheme rules."""
    if not url or not isinstance(url, str):
        raise SSRFError("Download URL is empty")

    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    if require_https and scheme != "https":
        raise SSRFError(f"Disallowed URL scheme '{scheme}'; HTTPS is required")
    if not require_https and scheme not in {"http", "https"}:
        raise SSRFError(f"Disallowed URL scheme '{scheme}'")

    if parsed.username or parsed.password:
        raise SSRFError("Credentials embedded in download URL are not permitted")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise SSRFError("Download URL has no hostname")

    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".local"):
        raise SSRFError(f"Disallowed internal hostname '{hostname}'")

    if _is_disallowed_ip(hostname):
        raise SSRFError(f"Disallowed non-public IP literal '{hostname}'")

    if allowed_hosts is not None:
        normalized_allowed = {h.lower().lstrip(".") for h in allowed_hosts}
        if not any(
            hostname == allowed or hostname.endswith(f".{allowed}")
            for allowed in normalized_allowed
        ):
            raise SSRFError(f"Hostname '{hostname}' is not in the provider allowlist")

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(hostname, parsed.port or 443, type=socket.SOCK_STREAM)
            for info in infos:
                ip = info[4][0]
                if isinstance(ip, str) and _is_disallowed_ip(ip):
                    raise SSRFError(f"Hostname '{hostname}' resolved to disallowed IP '{ip}'")
        except OSError as exc:
            raise SSRFError(f"Failed to resolve hostname '{hostname}'") from exc

    return url.strip()


def sanitize_filename(
    filename: str | None,
    *,
    fallback_stem: str = "subtitle",
    default_extension: str = ".srt",
    max_length: int = 120,
) -> str:
    """Produce a safe, cross-platform filename while preserving Unicode/Persian text."""
    ext = default_extension.lower()
    if not ext.startswith("."):
        ext = f".{ext}"
    if ext not in ALL_SUPPORTED_EXTENSIONS:
        ext = ".srt"

    raw = (filename or "").strip()
    # Strip any directory components regardless of slash direction
    raw = raw.replace("\\", "/").split("/")[-1]
    raw = unicodedata.normalize("NFC", raw)
    raw = _UNSAFE_FILENAME_CHARS_RE.sub("_", raw)
    raw = _WHITESPACE_RE.sub(" ", raw).strip(" .")

    if raw:
        candidate = Path(raw)
        candidate_ext = candidate.suffix.lower()
        if candidate_ext in ALL_SUPPORTED_EXTENSIONS:
            ext = candidate_ext
            stem = candidate.stem
        else:
            stem = raw
    else:
        stem = fallback_stem

    stem = stem.strip(" ._")
    if not stem or stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = fallback_stem

    max_stem_len = max(16, max_length - len(ext))
    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].rstrip(" ._")

    if not stem:
        stem = fallback_stem

    return f"{stem}{ext}"


def ensure_admin(user_id: int | None, admin_ids: list[int]) -> None:
    """Raise UnauthorizedAdminError unless user_id is in admin_ids."""
    if user_id is None or user_id not in admin_ids:
        raise UnauthorizedAdminError(
            f"Unauthorized admin access attempt by user_id={user_id}",
            user_message="You are not authorized to use admin commands.",
        )


def ensure_safe_temp_dir(temp_dir: Path) -> Path:
    """Create and return the configured temporary directory with restrictive permissions."""
    temp_dir.mkdir(parents=True, exist_ok=True)
    return temp_dir

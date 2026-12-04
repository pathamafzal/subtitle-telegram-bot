"""Unit tests for language normalization, filename sanitization, SSRF, and log redaction."""

from __future__ import annotations

import logging

import pytest
from app.core.exceptions import SSRFError, UnauthorizedAdminError
from app.core.logging import SecretRedactionFilter
from app.core.security import ensure_admin, sanitize_filename, validate_download_url
from app.utils.language import normalize_language, normalize_language_list


def test_language_normalization() -> None:
    assert normalize_language("fa") == "fa"
    assert normalize_language("Farsi") == "fa"
    assert normalize_language("Persian") == "fa"
    assert normalize_language("per") == "fa"
    assert normalize_language("فارسی") == "fa"
    assert normalize_language("en") == "en"
    assert normalize_language("eng") == "en"
    assert normalize_language("English") == "en"
    assert normalize_language("fr") is None
    assert normalize_language_list(["Farsi", "eng", "de", "fa"]) == ["fa", "en"]


def test_filename_sanitization_preserves_persian_and_blocks_traversal() -> None:
    safe_fa = sanitize_filename("../../زیرنویس_فارسی Interstellar 2014.srt")
    assert ".." not in safe_fa
    assert "/" not in safe_fa
    assert "زیرنویس_فارسی" in safe_fa
    assert safe_fa.endswith(".srt")

    win_reserved = sanitize_filename("CON.srt", fallback_stem="sub_fallback")
    assert win_reserved == "sub_fallback.srt"


def test_ssrf_url_validation() -> None:
    assert (
        validate_download_url(
            "https://dl.subdl.com/subtitle/123.zip",
            allowed_hosts={"dl.subdl.com", "api.subdl.com"},
        )
        == "https://dl.subdl.com/subtitle/123.zip"
    )

    for bad_url in [
        "http://dl.subdl.com/subtitle/123.zip",
        "https://127.0.0.1/secret",
        "https://10.0.0.5/internal",
        "https://169.254.169.254/latest/meta-data",
        "https://localhost/admin",
        "https://user:pass@dl.subdl.com/123.zip",
        "https://evil.example.com/123.zip",
    ]:
        with pytest.raises(SSRFError):
            validate_download_url(
                bad_url,
                allowed_hosts={"dl.subdl.com", "api.subdl.com"},
            )


def test_admin_check() -> None:
    ensure_admin(999, [999, 1000])
    with pytest.raises(UnauthorizedAdminError):
        ensure_admin(123, [999, 1000])


def test_secret_redaction_filter() -> None:
    flt = SecretRedactionFilter(["super-secret-key-123"])
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Calling API with super-secret-key-123 and Bearer abcdefghijklmno",
        args=(),
        exc_info=None,
    )
    flt.filter(rec)
    assert "super-secret-key-123" not in rec.msg
    assert "abcdefghijklmno" not in rec.msg
    assert "[REDACTED]" in rec.msg

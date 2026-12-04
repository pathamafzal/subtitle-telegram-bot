"""Unit tests for archive security validation and subtitle content encoding checks."""

from __future__ import annotations

import io
import zipfile

import pytest
from app.core.exceptions import (
    ArchiveSecurityError,
    EpisodeNotFoundError,
    FileTooLargeError,
    InvalidSubtitleError,
)
from app.utils.archive import extract_best_subtitle_from_zip, validate_zip_archive
from app.utils.subtitle_validator import validate_subtitle_content


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_extract_episode_from_season_pack_zip() -> None:
    srt_ep1 = b"1\n00:00:01,000 --> 00:00:03,000\nEpisode 1\n"
    srt_ep3 = "1\n00:00:01,000 --> 00:00:03,000\nقسمت سوم\n".encode()
    zbytes = _make_zip(
        {
            "Breaking.Bad.S02E01.srt": srt_ep1,
            "Breaking.Bad.S02E03.srt": srt_ep3,
            "readme.txt": b"info",
        }
    )
    summary = validate_zip_archive(zbytes)
    assert len(summary.subtitle_entries) == 2

    name, content = extract_best_subtitle_from_zip(zbytes, season=2, episode=3)
    assert "S02E03" in name
    assert "قسمت سوم".encode() in content


def test_zip_slip_traversal_rejected() -> None:
    zbytes = _make_zip({"../../evil.srt": b"1\n00:00:01,000 --> 00:00:02,000\nhi\n"})
    with pytest.raises(ArchiveSecurityError):
        validate_zip_archive(zbytes)


def test_episode_selection_rejects_other_episodes_including_number_prefix() -> None:
    subtitle = b"1\n00:00:01,000 --> 00:00:03,000\nExample\n"
    archive = _make_zip({"Show.S01E020.srt": subtitle, "Show.1x03.srt": subtitle})
    with pytest.raises(EpisodeNotFoundError):
        extract_best_subtitle_from_zip(archive, season=1, episode=2)


def test_zip_exceeding_max_entries_or_size_rejected() -> None:
    zbytes = _make_zip({f"sub_{i}.srt": b"1\n00:00:01,000 --> 00:00:02,000\nx\n" for i in range(5)})
    with pytest.raises(ArchiveSecurityError):
        validate_zip_archive(zbytes, max_entries=3)
    with pytest.raises(FileTooLargeError):
        validate_zip_archive(zbytes, max_uncompressed_bytes=50)


def test_validate_persian_cp1256_subtitle_and_reject_binaries() -> None:
    legacy_persian_text = "1\n00:00:01,000 --> 00:00:03,000\nسلام دنيا\n"
    cp1256_bytes = legacy_persian_text.encode("cp1256")
    validated = validate_subtitle_content(
        cp1256_bytes, expected_format="srt", preferred_language="fa"
    )
    assert validated.detected_format == "srt"
    assert validated.detected_encoding == "cp1256"
    assert "سلام دنيا" in validated.utf8_bytes.decode("utf-8")

    utf8_persian = "1\n00:00:01,000 --> 00:00:03,000\nسلام دنیا\n".encode()
    validated_utf8 = validate_subtitle_content(
        utf8_persian, expected_format="srt", preferred_language="fa"
    )
    assert validated_utf8.detected_encoding == "utf-8"
    assert "سلام دنیا" in validated_utf8.utf8_bytes.decode("utf-8")

    # Reject executable
    with pytest.raises(InvalidSubtitleError):
        validate_subtitle_content(b"MZ\x90\x00\x03\x00\x00\x00executable")

    # Reject HTML error page
    with pytest.raises(InvalidSubtitleError):
        validate_subtitle_content(b"<html><body>403 Forbidden</body></html>")

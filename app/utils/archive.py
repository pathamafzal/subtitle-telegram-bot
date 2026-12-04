"""Safe ZIP archive validation and selective subtitle extraction."""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from dataclasses import dataclass

from app.core.exceptions import (
    ArchiveSecurityError,
    EpisodeNotFoundError,
    FileTooLargeError,
    InvalidSubtitleError,
)
from app.core.security import SUPPORTED_SUBTITLE_EXTENSIONS, sanitize_filename

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_MAX_COMPRESSION_RATIO = 100
_EPISODE_TAG_RE = re.compile(
    r"(?<![a-z0-9])(?:s([0-9]{1,2})[ ._-]*e([0-9]{1,3})|([0-9]{1,2})x([0-9]{1,3}))(?![0-9])",
    re.IGNORECASE,
)


@dataclass(slots=True)
class ArchiveValidationSummary:
    """Metadata produced when validating a subtitle ZIP archive."""

    entry_count: int
    total_uncompressed_bytes: int
    subtitle_entries: list[str]


def _validate_member_name(member_name: str) -> None:
    """Reject directory traversal, absolute paths, drive prefixes, and null bytes."""
    if "\x00" in member_name:
        raise ArchiveSecurityError("Archive member name contains null byte")
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or _DRIVE_PREFIX_RE.match(normalized):
        raise ArchiveSecurityError(f"Archive contains absolute path '{member_name}'")
    clean_posix = posixpath.normpath(normalized)
    if clean_posix == ".." or clean_posix.startswith("../") or "/../" in f"/{normalized}":
        raise ArchiveSecurityError(f"Archive contains path traversal '{member_name}'")


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    # Unix file mode sits in upper 16 bits of external_attr; 0o120000 is symlink
    unix_mode = (info.external_attr >> 16) & 0o170000
    return unix_mode == 0o120000


def validate_zip_archive(
    archive_bytes: bytes,
    *,
    max_entries: int = 50,
    max_uncompressed_bytes: int = 10 * 1024 * 1024,
) -> ArchiveValidationSummary:
    """Validate ZIP structure, entry names, and decompression bounds without extracting."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(archive_bytes))
    except zipfile.BadZipFile as exc:
        raise InvalidSubtitleError(
            "Downloaded file is not a valid ZIP archive",
            user_message="The downloaded archive appears to be corrupted.",
        ) from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise ArchiveSecurityError(
                f"Archive has {len(infos)} entries, exceeding limit {max_entries}",
                user_message="The subtitle archive contains too many files and was rejected.",
            )

        total_size = 0
        subtitle_entries: list[str] = []

        for info in infos:
            _validate_member_name(info.filename)
            if _is_symlink(info):
                raise ArchiveSecurityError(
                    f"Archive contains forbidden symlink '{info.filename}'",
                    user_message="Unsafe archive rejected.",
                )
            if info.is_dir():
                continue

            if info.file_size < 0:
                raise ArchiveSecurityError("Invalid negative file size in archive")

            total_size += info.file_size
            if total_size > max_uncompressed_bytes:
                raise FileTooLargeError(
                    f"Archive size {total_size} exceeds limit {max_uncompressed_bytes}",
                    user_message="The subtitle archive exceeds the maximum extracted size limit.",
                )

            ratio = (info.file_size / info.compress_size) if info.compress_size > 0 else 0
            if ratio > _MAX_COMPRESSION_RATIO:
                raise ArchiveSecurityError(
                    f"Suspicious compression ratio for '{info.filename}'",
                    user_message="Suspicious subtitle archive rejected.",
                )

            ext = "." + info.filename.rsplit(".", 1)[-1].lower() if "." in info.filename else ""
            if ext in SUPPORTED_SUBTITLE_EXTENSIONS:
                subtitle_entries.append(info.filename)

        if not subtitle_entries:
            raise InvalidSubtitleError(
                "Archive contains no supported subtitle files (.srt, .ass, .ssa, .vtt)",
                user_message="The downloaded archive did not contain any supported subtitle files.",
            )

        return ArchiveValidationSummary(
            entry_count=len(infos),
            total_uncompressed_bytes=total_size,
            subtitle_entries=subtitle_entries,
        )


def episode_tags(filename: str) -> set[tuple[int, int]]:
    """Extract explicit season and episode pairs from a release or subtitle name."""
    return {
        (int(match[1] or match[3]), int(match[2] or match[4]))
        for match in _EPISODE_TAG_RE.finditer(filename)
    }


def _select_best_entry(
    entries: list[str],
    *,
    season: int | None = None,
    episode: int | None = None,
) -> str:
    if season is not None and episode is not None:
        matching = [entry for entry in entries if (season, episode) in episode_tags(entry)]
        if matching:
            entries = matching
        elif len(entries) != 1 or episode_tags(entries[0]):
            raise EpisodeNotFoundError(
                f"Archive has no identifiable subtitle for S{season:02d}E{episode:02d}",
                user_message="I couldn’t find the selected episode in this archive.",
            )

    # Prefer .srt over other formats if multiple exist
    for ext in (".srt", ".ass", ".ssa", ".vtt"):
        for entry in entries:
            if entry.lower().endswith(ext):
                return entry
    return entries[0]


def extract_best_subtitle_from_zip(
    archive_bytes: bytes,
    *,
    max_entries: int = 50,
    max_uncompressed_bytes: int = 10 * 1024 * 1024,
    season: int | None = None,
    episode: int | None = None,
) -> tuple[str, bytes]:
    """Safely extract the best matching subtitle file from a validated ZIP archive."""
    summary = validate_zip_archive(
        archive_bytes,
        max_entries=max_entries,
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    target = _select_best_entry(summary.subtitle_entries, season=season, episode=episode)

    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
        info = zf.getinfo(target)
        if info.file_size > max_uncompressed_bytes:
            raise FileTooLargeError("Selected subtitle entry exceeds size limit")

        chunks: list[bytes] = []
        read_total = 0
        with zf.open(info, "r") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                read_total += len(chunk)
                if read_total > max_uncompressed_bytes:
                    raise FileTooLargeError(
                        "Decompressed entry exceeded size limit (zip bomb protection)"
                    )
                chunks.append(chunk)

    safe_name = sanitize_filename(target)
    return safe_name, b"".join(chunks)

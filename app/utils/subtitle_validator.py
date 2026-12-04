"""Subtitle content validation, binary rejection, and encoding normalization."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.core.exceptions import InvalidSubtitleError

_EXECUTABLE_SIGNATURES: tuple[bytes, ...] = (
    b"MZ",  # PE/DOS executable
    b"\x7fELF",  # ELF executable
    b"\xca\xfe\xba\xbe",  # Mach-O / Java class
    b"\xfe\xed\xfa\xce",  # Mach-O 32
    b"\xfe\xed\xfa\xcf",  # Mach-O 64
    b"%PDF-",  # PDF document
    b"Rar!",  # RAR archive
    b"\x1f\x8b\x08",  # GZIP
    b"7z\xbc\xaf\x27\x1c",  # 7z
)

_SRT_TIMECODE_RE = re.compile(
    r"\d{1,2}:\d{2}:\d{2}[,.]\d{2,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{2,3}"
)
_VTT_TIMECODE_RE = re.compile(
    r"(?:\d{1,2}:)?\d{2}:\d{2}\.\d{3}\s*-->\s*(?:\d{1,2}:)?\d{2}:\d{2}\.\d{3}"
)
_HTML_REJECT_RE = re.compile(r"^\s*(?:<!doctype\s+html|<html|<script|<head)", re.IGNORECASE)


@dataclass(slots=True)
class ValidatedSubtitleContent:
    """Validated and UTF-8 normalized subtitle text/bytes."""

    text: str
    utf8_bytes: bytes
    detected_encoding: str
    detected_format: str


def _has_persian_or_arabic_chars(text: str) -> bool:
    return any("\u0600" <= ch <= "\u06ff" or "\u0750" <= ch <= "\u077f" for ch in text)


def decode_subtitle_bytes(raw: bytes, *, preferred_language: str | None = None) -> tuple[str, str]:
    """Decode subtitle bytes supporting UTF-8, UTF-16, and Persian/Western legacy encodings."""
    if not raw or not raw.strip():
        raise InvalidSubtitleError(
            "Downloaded subtitle file is empty",
            user_message="The downloaded subtitle file was empty.",
        )

    for sig in _EXECUTABLE_SIGNATURES:
        if raw.startswith(sig):
            raise InvalidSubtitleError(
                "Rejected binary or non-subtitle file signature",
                user_message=(
                    "The downloaded file failed security validation (not a valid subtitle)."
                ),
            )

    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16"), "utf-16"

    if b"\x00" in raw:
        raise InvalidSubtitleError(
            "Rejected file containing unexpected null bytes",
            user_message="The downloaded file appears to be binary rather than a subtitle.",
        )

    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass

    # For Persian subtitles, prioritize cp1256 (Windows-1256) and iso-8859-6 before cp1252
    candidate_encodings = (
        ("cp1256", "iso-8859-6", "cp1252", "latin-1")
        if preferred_language == "fa"
        else ("cp1252", "cp1256", "iso-8859-6", "latin-1")
    )

    for enc in candidate_encodings:
        try:
            decoded = raw.decode(enc)
            if enc == "cp1252" and preferred_language == "fa":
                continue
            return decoded, enc
        except UnicodeDecodeError:
            continue

    # Last fallback: try cp1256 if Persian chars appear cleanly, else replace errors safely
    try:
        decoded_fa = raw.decode("cp1256")
        if _has_persian_or_arabic_chars(decoded_fa):
            return decoded_fa, "cp1256"
    except UnicodeDecodeError:
        pass

    raise InvalidSubtitleError(
        "Unable to decode subtitle bytes using supported encodings",
        user_message="Could not decode subtitle text encoding.",
    )


def validate_subtitle_content(
    raw: bytes,
    *,
    expected_format: str = "srt",
    preferred_language: str | None = None,
) -> ValidatedSubtitleContent:
    """Validate that raw bytes represent a real subtitle file and normalize to UTF-8."""
    text, encoding = decode_subtitle_bytes(raw, preferred_language=preferred_language)
    stripped = text.lstrip("\ufeff \t\r\n")

    if _HTML_REJECT_RE.match(stripped):
        raise InvalidSubtitleError(
            "Rejected HTML/script response masquerading as subtitle",
            user_message="Provider returned an HTML error page instead of a subtitle file.",
        )

    fmt = expected_format.lower().lstrip(".")
    detected_format = fmt

    if stripped.startswith("WEBVTT"):
        detected_format = "vtt"
        if not _VTT_TIMECODE_RE.search(text) and "-->" not in text:
            raise InvalidSubtitleError("VTT file missing cue timestamps")
    elif "[Script Info]" in text or "Dialogue:" in text:
        detected_format = "ssa" if fmt == "ssa" else "ass"
        if "Dialogue:" not in text and "[Events]" not in text:
            raise InvalidSubtitleError("ASS/SSA file missing [Events] / Dialogue entries")
    elif _SRT_TIMECODE_RE.search(text):
        detected_format = "srt"
    elif _VTT_TIMECODE_RE.search(text):
        detected_format = "vtt"
    else:
        raise InvalidSubtitleError(
            "Content does not match supported subtitle formats (.srt, .ass, .ssa, .vtt)",
            user_message="The downloaded file is not a recognized subtitle format.",
        )

    # Normalize line endings and ensure UTF-8 bytes preserve Unicode/Persian cleanly
    normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
    utf8_bytes = normalized_text.encode("utf-8")

    return ValidatedSubtitleContent(
        text=normalized_text,
        utf8_bytes=utf8_bytes,
        detected_encoding=encoding,
        detected_format=detected_format,
    )

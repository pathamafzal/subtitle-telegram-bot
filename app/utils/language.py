"""Language code normalization for Persian and English subtitles."""

from __future__ import annotations

from collections.abc import Iterable

_PERSIAN_ALIASES: frozenset[str] = frozenset(
    {
        "fa",
        "fa-ir",
        "fa_ir",
        "per",
        "fas",
        "farsi",
        "persian",
        "farsi_persian",
        "farsi/persian",
        "فارسی",
    }
)

_ENGLISH_ALIASES: frozenset[str] = frozenset(
    {
        "en",
        "en-us",
        "en_us",
        "en-gb",
        "en_gb",
        "eng",
        "english",
    }
)

SUPPORTED_LANGUAGES: tuple[str, ...] = ("fa", "en")

LANGUAGE_LABELS: dict[str, str] = {
    "fa": "Persian",
    "en": "English",
}


def normalize_language(raw: str | None) -> str | None:
    """Normalize a provider or user language string to 'fa' or 'en', or None if unsupported."""
    if not raw:
        return None
    cleaned = raw.strip().lower().replace(" ", "_")
    if cleaned in _PERSIAN_ALIASES:
        return "fa"
    if cleaned in _ENGLISH_ALIASES:
        return "en"
    return None


def normalize_language_list(languages: Iterable[str] | None) -> list[str]:
    """Normalize and deduplicate requested languages, preserving order."""
    if not languages:
        return list(SUPPORTED_LANGUAGES)
    seen: list[str] = []
    for lang in languages:
        norm = normalize_language(lang)
        if norm and norm not in seen:
            seen.append(norm)
    return seen or list(SUPPORTED_LANGUAGES)


def language_display_name(code: str) -> str:
    """Return human-readable label for a canonical language code."""
    norm = normalize_language(code) or code
    return LANGUAGE_LABELS.get(norm, norm.upper())


def to_opensubtitles_languages(languages: Iterable[str]) -> str:
    """Format canonical language codes for OpenSubtitles REST API v1 (sorted comma-separated)."""
    normalized = sorted({lang for item in languages if (lang := normalize_language(item))})
    return ",".join(normalized or ["en", "fa"])


def to_subdl_languages(languages: Iterable[str]) -> str:
    """Format canonical language codes for SubDL API v2 (comma-separated lowercase)."""
    normalized = sorted({lang for item in languages if (lang := normalize_language(item))})
    return ",".join(normalized or ["en", "fa"])

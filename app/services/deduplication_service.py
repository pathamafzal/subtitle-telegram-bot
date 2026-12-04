"""Subtitle deduplication preserving release specificity and provider provenance."""

from __future__ import annotations

import re

from app.schemas.subtitle import SubtitleResult

_NORMALIZE_RELEASE_RE = re.compile(r"[^a-z0-9]+")
_DOWNLOAD_KEYS = {"n_id", "unpack_count", "unpack_url", "archive_url", "full_season"}


def _normalize_release(release_name: str) -> str:
    return _NORMALIZE_RELEASE_RE.sub("", release_name.lower())


class DeduplicationService:
    """Deduplicates identical subtitle entries without merging distinct releases."""

    def deduplicate(self, results: list[SubtitleResult]) -> list[SubtitleResult]:
        """Deduplicate results while preserving provider provenance."""
        seen_by_provider_key: dict[tuple[str, str], int] = {}
        seen_by_signature: dict[tuple[str, ...], int] = {}
        deduped: list[SubtitleResult] = []

        for item in results:
            # 1. Exact same provider + provider_file_id
            prov_key = (item.provider, item.provider_file_id)
            if prov_key in seen_by_provider_key:
                idx = seen_by_provider_key[prov_key]
                deduped[idx] = self._merge_entries(deduped[idx], item)
                continue

            # 2. Content/release equivalence across providers
            sig_key = self._build_signature_key(item)
            if sig_key is not None and sig_key in seen_by_signature:
                idx = seen_by_signature[sig_key]
                deduped[idx] = self._merge_entries(deduped[idx], item)
                continue

            idx = len(deduped)
            provenance = list(dict.fromkeys(item.provenance or [item.provider]))
            deduped.append(item.model_copy(update={"provenance": provenance}))
            seen_by_provider_key[prov_key] = idx
            if sig_key is not None:
                seen_by_signature[sig_key] = idx

        return deduped

    def _build_signature_key(self, item: SubtitleResult) -> tuple[str, ...] | None:
        file_hash = str(item.metadata.get("file_hash") or "").strip().lower()
        if file_hash:
            return ("hash", item.language, file_hash)

        norm_release = _normalize_release(item.release_name)
        if not norm_release:
            return None

        # Keep distinct releases separate: include resolution, source, codec, group, fps, format
        fps_str = f"{item.fps:.3f}" if item.fps is not None else ""
        return (
            "release",
            item.language,
            (item.media_id or "").lower(),
            norm_release,
            item.file_format.lower(),
            (item.resolution or "").lower(),
            (item.source_type or "").lower(),
            (item.codec or "").lower(),
            (item.release_group or "").lower(),
            fps_str,
        )

    def _merge_entries(self, existing: SubtitleResult, incoming: SubtitleResult) -> SubtitleResult:
        provenance = list(
            dict.fromkeys([*(existing.provenance or [existing.provider]), incoming.provider])
        )
        # Keep the higher-scored or richer metadata primary entry
        primary = existing
        secondary = incoming
        if incoming.match_score > existing.match_score:
            primary, secondary = incoming, existing

        merged_meta = {
            key: value for key, value in secondary.metadata.items() if key not in _DOWNLOAD_KEYS
        }
        merged_meta.update(primary.metadata)
        merged_meta["alternate_sources"] = [
            {
                "provider": secondary.provider,
                "provider_file_id": secondary.provider_file_id,
                "download_url": secondary.download_url,
                "metadata": {
                    key: value
                    for key, value in secondary.metadata.items()
                    if key != "alternate_sources"
                },
            }
        ]

        return primary.model_copy(
            update={
                "provenance": provenance,
                "fps": primary.fps if primary.fps is not None else secondary.fps,
                "downloads": max(primary.downloads, secondary.downloads),
                "metadata": merged_meta,
            }
        )

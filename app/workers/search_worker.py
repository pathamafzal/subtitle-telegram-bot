"""ARQ background worker task for multi-provider search aggregation."""

from __future__ import annotations

from typing import Any

from app.core.logging import get_logger
from app.schemas.media import MediaCandidate, ParsedQuery
from app.services.aggregation_service import SubtitleAggregationService

logger = get_logger(__name__)


async def run_background_search(
    ctx: dict[str, Any],
    *,
    parsed_payload: dict[str, Any],
    selected_media_payload: dict[str, Any] | None = None,
    languages: list[str] | None = None,
) -> dict[str, Any]:
    """Execute multi-provider search in worker and return serialized response."""
    aggregation_service: SubtitleAggregationService = ctx["aggregation_service"]
    parsed = ParsedQuery.model_validate(parsed_payload)
    selected_media = (
        MediaCandidate.model_validate(selected_media_payload) if selected_media_payload else None
    )
    response = await aggregation_service.aggregate(
        parsed,
        selected_media=selected_media,
        languages=languages,
    )
    logger.info(
        "Background search completed for '%s': %d results",
        parsed.clean_title,
        len(response.all_results),
    )
    return response.model_dump(mode="json")

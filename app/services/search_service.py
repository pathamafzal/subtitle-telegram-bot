"""Search orchestration, session state management, and database logging."""

from __future__ import annotations

import time
import uuid

from app.core.cache import CacheManager
from app.core.config import Settings
from app.core.exceptions import CallbackExpiredError
from app.core.logging import get_logger
from app.database.repositories.media_repository import MediaRepository
from app.database.repositories.provider_repository import ProviderRepository
from app.database.repositories.search_repository import SearchRepository
from app.database.repositories.user_repository import UserRepository
from app.database.session import DatabaseManager
from app.schemas.media import MediaCandidate, ParsedQuery
from app.schemas.search import AggregatedSearchResponse, SearchSessionState
from app.services.aggregation_service import SubtitleAggregationService
from app.services.media_service import MediaIdentificationService
from app.utils.language import SUPPORTED_LANGUAGES

logger = get_logger(__name__)


class SearchService:
    """Coordinates query parsing, media identification, search aggregation, and session state."""

    def __init__(
        self,
        settings: Settings,
        media_service: MediaIdentificationService,
        aggregation_service: SubtitleAggregationService,
        *,
        cache: CacheManager | None = None,
        db: DatabaseManager | None = None,
    ) -> None:
        self.settings = settings
        self.media_service = media_service
        self.aggregation_service = aggregation_service
        self.cache = cache
        self.db = db
        # Fallback in-memory session cache when Redis is unavailable in unit tests
        self._local_sessions: dict[str, SearchSessionState] = {}

    async def prepare_search(self, raw_query: str) -> tuple[ParsedQuery, list[MediaCandidate]]:
        """Parse user text and resolve candidate media matches."""
        parsed = self.media_service.parse_query(raw_query)
        candidates = await self.media_service.identify_media(parsed)
        return parsed, candidates

    async def create_session(
        self,
        *,
        telegram_user_id: int,
        raw_query: str,
        parsed: ParsedQuery,
        candidates: list[MediaCandidate],
    ) -> SearchSessionState:
        """Create and persist a short-lived search session for inline keyboard navigation."""
        session_id = uuid.uuid4().hex[:10]
        state = SearchSessionState(
            session_id=session_id,
            telegram_user_id=telegram_user_id,
            raw_query=raw_query,
            parsed_query=parsed,
            candidates=candidates,
            selected_media=candidates[0] if len(candidates) == 1 else None,
        )
        await self.save_session(state)
        return state

    async def save_session(self, state: SearchSessionState) -> None:
        self._local_sessions[state.session_id] = state
        if self.cache is not None:
            await self.cache.set_json(
                "session",
                state.session_id,
                state.model_dump(mode="json"),
                ttl_seconds=self.settings.cache_ttl_callback_seconds,
            )

    async def get_session(self, session_id: str, *, telegram_user_id: int) -> SearchSessionState:
        """Load search session and enforce ownership by telegram_user_id."""
        state: SearchSessionState | None = None
        if self.cache is not None:
            raw = await self.cache.get_json("session", session_id)
            if isinstance(raw, dict):
                state = SearchSessionState.model_validate(raw)
        if state is None:
            state = self._local_sessions.get(session_id)
        if state is None:
            raise CallbackExpiredError(
                f"Search session '{session_id}' not found or expired",
                user_message="This search menu has expired. Please send your search query again.",
            )
        if state.telegram_user_id != telegram_user_id:
            raise CallbackExpiredError(
                f"Session ownership mismatch for user {telegram_user_id}",
                user_message="This search menu belongs to another user.",
            )
        return state

    async def run_search_for_session(
        self,
        state: SearchSessionState,
        *,
        selected_media: MediaCandidate | None = None,
        languages: list[str] | None = None,
        username: str | None = None,
    ) -> tuple[SearchSessionState, AggregatedSearchResponse]:
        """Execute provider aggregation, update session state, and persist search telemetry."""
        start = time.monotonic()
        media_cand = (
            selected_media
            or state.selected_media
            or (state.candidates[0] if state.candidates else None)
        )
        target_langs = languages or list(SUPPORTED_LANGUAGES)

        response = await self.aggregation_service.aggregate(
            state.parsed_query,
            selected_media=media_cand,
            languages=target_langs,
        )
        latency_ms = int((time.monotonic() - start) * 1000)

        updated_state = state.model_copy(
            update={
                "selected_media": media_cand,
                "results_by_language": response.results_by_language,
                "provider_summaries": response.provider_summaries,
                "all_providers_failed": response.all_providers_failed,
            }
        )
        await self.save_session(updated_state)
        await self._persist_search_history(
            telegram_user_id=state.telegram_user_id,
            username=username,
            parsed=state.parsed_query,
            media_cand=media_cand,
            response=response,
            latency_ms=latency_ms,
        )
        return updated_state, response

    async def _persist_search_history(
        self,
        *,
        telegram_user_id: int,
        username: str | None,
        parsed: ParsedQuery,
        media_cand: MediaCandidate | None,
        response: AggregatedSearchResponse,
        latency_ms: int,
    ) -> None:
        if self.db is None:
            return
        try:
            async with self.db.session() as session:
                user_repo = UserRepository(session)
                media_repo = MediaRepository(session)
                search_repo = SearchRepository(session)
                prov_repo = ProviderRepository(session)

                user = await user_repo.get_or_create(telegram_user_id, username=username)
                await user_repo.increment_search_count(user.id)

                media_id: int | None = None
                if media_cand:
                    media = await media_repo.upsert_media(
                        title=media_cand.title,
                        media_type=media_cand.media_type.value,
                        release_year=media_cand.release_year,
                        imdb_id=media_cand.imdb_id,
                        tmdb_id=media_cand.tmdb_id,
                    )
                    media_id = media.id

                status = "success" if response.all_results else "empty"
                search_row = await search_repo.create_search(
                    user_id=user.id,
                    media_id=media_id,
                    raw_query=parsed.raw_query[:512],
                    normalized_query=parsed.clean_title[:255],
                    parsed_metadata=parsed.model_dump(mode="json"),
                    selected_language=None,
                    results_count=len(response.all_results),
                    cache_hit=response.cache_hit,
                    latency_ms=latency_ms,
                    status=status,
                )

                # Store top 20 results for analytics and auditability
                if response.all_results:
                    provider_ids: dict[str, int] = {}
                    records = []
                    for item in response.all_results[:20]:
                        if item.provider not in provider_ids:
                            prov = await prov_repo.get_or_create(item.provider)
                            provider_ids[item.provider] = prov.id
                        records.append(
                            {
                                "provider_id": provider_ids[item.provider],
                                "provider_name": item.provider,
                                "provider_file_id": item.provider_file_id,
                                "media_external_id": item.media_id,
                                "title": item.title[:255],
                                "language": item.language,
                                "release_name": item.release_name[:512],
                                "file_format": item.file_format[:16],
                                "fps": item.fps,
                                "resolution": item.resolution,
                                "downloads_count": item.downloads,
                                "rating": item.rating,
                                "match_score": item.match_score,
                                "score_breakdown": (
                                    item.score_breakdown.model_dump(mode="json")
                                    if item.score_breakdown
                                    else {}
                                ),
                                "metadata_json": item.metadata,
                            }
                        )
                    await search_repo.save_subtitle_results(
                        search_id=search_row.id,
                        records=records,
                    )
        except Exception as exc:
            logger.warning("Failed to persist search history: %s", exc)

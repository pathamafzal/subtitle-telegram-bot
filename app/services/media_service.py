"""Media query parsing and optional TMDB metadata identification."""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any

import httpx

from app.core.cache import CacheManager
from app.core.config import Settings
from app.core.exceptions import ProviderError
from app.core.logging import get_logger
from app.providers.subdl import SubDLProvider
from app.schemas.media import MediaCandidate, MediaType, ParsedQuery

logger = get_logger(__name__)

_IMDB_RE = re.compile(r"\b(tt\d{6,9})\b", re.IGNORECASE)
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_PERSIAN_LETTERS = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "ه", "\u200c": " "})
_PERSIAN_DIACRITICS = re.compile(r"[\u0640\u064b-\u065f\u0670]")
_PERSIAN_SCRIPT = re.compile(r"[\u0621-\u064a\u0671-\u06d3]")
_SERIES_SEPARATOR = r"[\s._:/،\-]*"
_SEASON_NUMBER = rf"(?:season|seas|ssn|s|فصل|سیزن){_SERIES_SEPARATOR}([0-9]{{1,2}})"
_EPISODE_NUMBER = rf"(?:episode|epis|ep|e|قسمت|اپیزود){_SERIES_SEPARATOR}([0-9]{{1,3}})"
_SERIES_COORDINATES = re.compile(
    rf"(?<![^\s._:/،()\[\]\-])(?:"
    rf"{_SEASON_NUMBER}(?:{_SERIES_SEPARATOR}{_EPISODE_NUMBER})?"
    rf"|{_EPISODE_NUMBER}(?:{_SERIES_SEPARATOR}{_SEASON_NUMBER})?"
    rf"|([0-9]{{1,2}}){_SERIES_SEPARATOR}[x×]{_SERIES_SEPARATOR}([0-9]{{1,3}})"
    rf")(?=$|[\s._:/،()\[\]\-])",
    re.IGNORECASE,
)
_RESOLUTION_RE = re.compile(r"\b(2160p|4k|1080p|720p|480p|360p)\b", re.IGNORECASE)
_SOURCE_RE = re.compile(
    r"\b(blu-?ray|bdrip|brrip|web-?dl|webrip|hdtv|dvdrip|hdrip|remux|uhd)\b",
    re.IGNORECASE,
)
_CODEC_RE = re.compile(r"\b(x265|h\.?265|hevc|x264|h\.?264|avc|xvid|av1)\b", re.IGNORECASE)
_AUDIO_OR_NOISE_RE = re.compile(
    r"\b(aac|ac3|dts(?:-hd)?|ddp?\d(?:\.\d)?|atmos|10bit|hdr10?|proper|repack|extended|unrated|multi)\b",
    re.IGNORECASE,
)
_GROUP_RE = re.compile(r"-([A-Za-z0-9]{2,20})(?:\.(?:mkv|mp4|avi|srt|ass|vtt))?$", re.IGNORECASE)
_FILE_EXT_RE = re.compile(r"\.(mkv|mp4|avi|mov|wmv|m4v|srt|ass|ssa|vtt)$", re.IGNORECASE)
_YEAR_RE = re.compile(r"(?:^|[\s._(\[])((?:19|20)\d{2})(?:$|[\s._)\]])")
_TVMAZE_URL = "https://api.tvmaze.com"
_WIKIDATA_URL = "https://www.wikidata.org/w/api.php"
_WIKIDATA_HEADERS = {"User-Agent": "SubtitleTelegramBot/1.0 (Wikidata title lookup)"}


def _normalize_title_text(text: str) -> str:
    return _PERSIAN_DIACRITICS.sub("", text.translate(_DIGITS).translate(_PERSIAN_LETTERS))


def _series_numbers(match: re.Match[str]) -> tuple[int | None, int | None]:
    season = match[1] or match[4] or match[5]
    episode = match[2] or match[3] or match[6]
    return int(season) if season else None, int(episode) if episode else None


class MediaIdentificationService:
    """Parses user queries into structured media metadata and optionally resolves via TMDB."""

    def __init__(
        self,
        settings: Settings,
        *,
        cache: CacheManager | None = None,
        http_client: httpx.AsyncClient | None = None,
        subdl: SubDLProvider | None = None,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self._http_client = http_client
        self._tmdb_client: httpx.AsyncClient | None = None
        self._owns_client = http_client is None
        self._tmdb_key = settings.tmdb_api_key.get_secret_value().strip()
        self._tmdb_enabled = settings.tmdb_enabled and bool(self._tmdb_key)
        self._tmdb_proxy = settings.tmdb_proxy_url.get_secret_value().strip()
        self._subdl = subdl

    async def close(self) -> None:
        if self._tmdb_client is not None:
            await self._tmdb_client.aclose()
            self._tmdb_client = None
        if self._owns_client and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.settings.tmdb_timeout_seconds)
            )
            self._owns_client = True
        return self._http_client

    def parse_query(self, raw_query: str) -> ParsedQuery:
        """Extract clean title, year, season/episode, and release metadata without over-assuming."""
        raw = raw_query.strip()
        working = _normalize_title_text(raw)

        imdb_match = _IMDB_RE.search(working)
        imdb_id = imdb_match.group(1).lower() if imdb_match else None

        is_filename_style = bool(
            _FILE_EXT_RE.search(working) or ("." in working and working.count(".") >= 2)
        )
        working = _FILE_EXT_RE.sub("", working)

        # Extract release group from end before stripping separators
        group_match = _GROUP_RE.search(working)
        release_group = group_match.group(1) if group_match else None
        has_release_hint = bool(
            is_filename_style or _RESOLUTION_RE.search(working) or _CODEC_RE.search(working)
        )
        if group_match and has_release_hint:
            working = working[: group_match.start()]

        # Extract technical release tokens
        res_match = _RESOLUTION_RE.search(working)
        resolution = res_match.group(1).lower() if res_match else None
        if resolution == "4k":
            resolution = "2160p"

        src_match = _SOURCE_RE.search(working)
        source_type = src_match.group(1).lower().replace("-", "") if src_match else None

        cod_match = _CODEC_RE.search(working)
        codec = cod_match.group(1).lower().replace(".", "") if cod_match else None

        # Season & Episode detection
        season: int | None = None
        episode: int | None = None
        media_type = MediaType.UNKNOWN
        ep_cut_index: int | None = None

        coordinates = _SERIES_COORDINATES.search(working)
        if coordinates:
            season, episode = _series_numbers(coordinates)
            media_type = MediaType.TV
            ep_cut_index = coordinates.start()

        # Find earliest technical token cut point so title isn't polluted by trailing release info
        cut_indices: list[int] = []
        if ep_cut_index is not None:
            cut_indices.append(ep_cut_index)
        for token_match in (res_match, src_match, cod_match):
            if token_match is not None:
                cut_indices.append(token_match.start())

        title_portion = working[: min(cut_indices)] if cut_indices else working

        # Replace dots/underscores used as spaces in scene release names
        if "." in title_portion and " " not in title_portion.strip() or is_filename_style:
            title_portion = title_portion.replace(".", " ")
        title_portion = title_portion.replace("_", " ")

        # Extract year conservatively: only treat trailing/bracketed 4-digit year as release year
        # when there is a non-empty title before it (protects titles like "1917" or "2012")
        release_year: int | None = None
        year_matches = list(_YEAR_RE.finditer(title_portion))
        if year_matches:
            last_year = year_matches[-1]
            before_year = title_portion[: last_year.start()].strip(" -([.")
            if before_year:
                candidate_year = int(last_year.group(1))
                if 1900 <= candidate_year <= 2035:
                    release_year = candidate_year
                    title_portion = (
                        title_portion[: last_year.start()] + " " + title_portion[last_year.end() :]
                    )

        # Clean noise & punctuation
        title_portion = _IMDB_RE.sub("", title_portion)
        title_portion = _AUDIO_OR_NOISE_RE.sub("", title_portion)
        clean_title = re.sub(r"[\[\]()]+", " ", title_portion)
        clean_title = re.sub(r"\s+", " ", clean_title).strip(" -.")

        if not clean_title:
            clean_title = imdb_id or raw

        return ParsedQuery(
            raw_query=raw,
            clean_title=clean_title,
            release_year=release_year,
            media_type=media_type,
            season=season,
            episode=episode,
            resolution=resolution,
            source_type=source_type,
            codec=codec,
            release_group=release_group,
            imdb_id=imdb_id,
            is_filename_style=is_filename_style,
        )

    def parse_series_coordinates(self, text: str) -> tuple[int | None, int | None] | None:
        """Parse a season/episode follow-up with no title in it."""
        match = _SERIES_COORDINATES.fullmatch(_normalize_title_text(text).strip())
        return _series_numbers(match) if match else None

    async def identify_media(self, parsed: ParsedQuery) -> list[MediaCandidate]:
        """Resolve ambiguous titles before searching for subtitle files."""
        fallback = MediaCandidate(
            title=parsed.clean_title,
            media_type=parsed.media_type,
            release_year=parsed.release_year,
            imdb_id=parsed.imdb_id,
            confidence=1.0 if parsed.imdb_id else 0.8,
            source="parser",
        )
        subdl = self._subdl
        use_subdl = subdl is not None and subdl.enabled and subdl.is_configured
        if parsed.imdb_id or not (self._tmdb_enabled or use_subdl):
            return [fallback]

        sources = f"tmdb={self._tmdb_enabled}|subdl={use_subdl}"
        signature = f"v2|{sources}|{parsed.clean_title}|{parsed.media_type}|{parsed.release_year}"
        cache_key = hashlib.sha256(signature.casefold().encode()).hexdigest()[:24]
        if self.cache is not None:
            cached = await self.cache.get_json("media_id", cache_key)
            if isinstance(cached, list) and cached:
                return [MediaCandidate.model_validate(item) for item in cached]

        candidates = await self._search_tmdb(parsed) if self._tmdb_enabled else []
        if not candidates and subdl is not None and use_subdl:
            try:
                candidates = await subdl.identify_media(parsed)
            except ProviderError as exc:
                logger.warning("SubDL title lookup failed: %s", exc.message)
            else:
                if not candidates and _PERSIAN_SCRIPT.search(parsed.clean_title):
                    candidates = await self._find_persian_title(parsed, subdl)
        if not candidates:
            return [fallback]

        if parsed.release_year:
            candidates.sort(key=lambda candidate: candidate.release_year != parsed.release_year)
        if self.cache is not None:
            await self.cache.set_json(
                "media_id",
                cache_key,
                [c.model_dump(mode="json") for c in candidates],
                ttl_seconds=self.settings.cache_ttl_media_seconds,
            )
        return candidates

    async def _find_persian_title(
        self, parsed: ParsedQuery, subdl: SubDLProvider
    ) -> list[MediaCandidate]:
        """Resolve Persian labels and aliases through IMDb IDs when SubDL finds no title."""
        try:
            async with asyncio.timeout(4):
                client = self._get_client()
                response = await client.get(
                    _WIKIDATA_URL,
                    headers=_WIKIDATA_HEADERS,
                    params={
                        "action": "wbsearchentities",
                        "language": "fa",
                        "format": "json",
                        "search": parsed.clean_title,
                        "limit": 5,
                    },
                )
                response.raise_for_status()
                preferred_entities: dict[str, bool] = {}
                for item in response.json().get("search", []):
                    entity_id = str(item.get("id", ""))
                    if re.fullmatch(r"Q[0-9]+", entity_id):
                        alias = _normalize_title_text(
                            str((item.get("match") or {}).get("text", ""))
                        )
                        preferred_entities[entity_id] = (
                            " ".join(alias.casefold().split()) == parsed.clean_title.casefold()
                        )
                if not preferred_entities:
                    return []
                response = await client.get(
                    _WIKIDATA_URL,
                    headers=_WIKIDATA_HEADERS,
                    params={
                        "action": "wbgetentities",
                        "ids": "|".join(preferred_entities),
                        "props": "claims",
                        "format": "json",
                    },
                )
                response.raise_for_status()
                entities = response.json().get("entities", {})
                imdb_ids: dict[str, bool] = {}
                for entity_id, preferred in preferred_entities.items():
                    statements = entities.get(entity_id, {}).get("claims", {}).get("P345", [])
                    for statement in statements:
                        value = statement.get("mainsnak", {}).get("datavalue", {}).get("value")
                        if isinstance(value, str) and _IMDB_RE.fullmatch(value):
                            imdb_id = value.lower()
                            imdb_ids[imdb_id] = imdb_ids.get(imdb_id, False) or preferred
                            break

                async def resolve(imdb_id: str) -> list[MediaCandidate]:
                    lookup = parsed.model_copy(update={"clean_title": imdb_id})
                    try:
                        matches = await subdl.identify_media(lookup)
                    except ProviderError:
                        return []
                    return [candidate for candidate in matches if candidate.imdb_id == imdb_id]

                results = await asyncio.gather(*(resolve(imdb_id) for imdb_id in imdb_ids))
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            logger.info("Wikidata title lookup unavailable: %s", type(exc).__name__)
            return []
        exact = [
            candidate
            for matches, preferred in zip(results, imdb_ids.values(), strict=True)
            if preferred
            for candidate in matches
        ]
        return (exact or [candidate for matches in results for candidate in matches])[:6]

    async def _search_tmdb(self, parsed: ParsedQuery) -> list[MediaCandidate]:
        """Query TMDB API v3 strictly for metadata/identification."""
        base = self.settings.tmdb_base_url.rstrip("/")
        headers = {"Accept": "application/json"}
        params: dict[str, Any] = {"api_key": self._tmdb_key, "query": parsed.clean_title}
        if _PERSIAN_SCRIPT.search(parsed.clean_title):
            params["language"] = "fa-IR"

        endpoint = "/search/multi"
        if parsed.media_type == MediaType.MOVIE:
            endpoint = "/search/movie"
            if parsed.release_year:
                params["year"] = parsed.release_year
        elif parsed.media_type == MediaType.TV:
            endpoint = "/search/tv"
            if parsed.release_year:
                params["first_air_date_year"] = parsed.release_year

        try:
            if self._tmdb_proxy and self._owns_client and self._tmdb_client is None:
                self._tmdb_client = httpx.AsyncClient(
                    timeout=httpx.Timeout(self.settings.tmdb_timeout_seconds),
                    proxy=self._tmdb_proxy,
                )
            client = self._tmdb_client or self._get_client()
            resp = await client.get(f"{base}{endpoint}", headers=headers, params=params)
            if resp.status_code >= 400:
                logger.warning("TMDB metadata lookup returned status %s", resp.status_code)
                return []
            data = resp.json()
        except Exception as exc:
            logger.warning("TMDB metadata lookup failed: %s", exc)
            return []

        raw_results = data.get("results") or []
        candidates: list[MediaCandidate] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            item_type = item.get("media_type") or (
                parsed.media_type.value if parsed.media_type != MediaType.UNKNOWN else "movie"
            )
            if item_type not in {"movie", "tv"}:
                continue
            title = item.get("title") or item.get("name")
            if not title:
                continue
            date_str = item.get("release_date") or item.get("first_air_date") or ""
            year = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else None
            tmdb_id = item.get("id")
            imdb_id = await self._fetch_tmdb_imdb_id(client, base, item_type, tmdb_id)

            candidates.append(
                MediaCandidate(
                    title=str(title),
                    media_type=MediaType(item_type),
                    release_year=year,
                    imdb_id=imdb_id,
                    tmdb_id=int(tmdb_id) if isinstance(tmdb_id, int) else None,
                    overview=(str(item.get("overview") or "")[:180] or None),
                    confidence=0.9 if year == parsed.release_year else 0.75,
                    source="tmdb",
                )
            )
            if len(candidates) == 6:
                break
        return candidates

    async def _fetch_tmdb_imdb_id(
        self, client: httpx.AsyncClient, base: str, media_type: str, tmdb_id: Any
    ) -> str | None:
        if not isinstance(tmdb_id, int):
            return None
        try:
            resp = await client.get(
                f"{base}/{media_type}/{tmdb_id}/external_ids",
                params={"api_key": self._tmdb_key},
            )
            if resp.status_code == 200:
                imdb = resp.json().get("imdb_id")
                return str(imdb) if imdb else None
        except Exception:
            return None
        return None

    async def get_series_episodes(self, series: MediaCandidate) -> dict[int, list[int]]:
        """Return episode numbers organized by season for the selected series."""
        identity = series.imdb_id or f"{series.title.casefold()}|{series.release_year or ''}"
        cache_key = hashlib.sha256(identity.encode()).hexdigest()[:24]
        if self.cache is not None:
            cached = await self.cache.get_json("series_episodes", cache_key)
            if isinstance(cached, dict) and cached:
                return {int(season): episodes for season, episodes in cached.items()}

        try:
            async with asyncio.timeout(5):
                client = self._get_client()
                show_id = await self._find_tvmaze_show(client, series)
                if show_id is None:
                    return {}
                response = await client.get(
                    f"{_TVMAZE_URL}/shows/{show_id}/episodes", follow_redirects=False
                )
                response.raise_for_status()
                items = response.json()
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            logger.info("TVmaze episode lookup unavailable: %s", type(exc).__name__)
            return {}

        seasons: dict[int, set[int]] = {}
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            season, episode = item.get("season"), item.get("number")
            if type(season) is int and season >= 0 and type(episode) is int and episode > 0:
                seasons.setdefault(season, set()).add(episode)
        episodes_by_season = {season: sorted(numbers) for season, numbers in seasons.items()}
        if episodes_by_season and self.cache is not None:
            await self.cache.set_json(
                "series_episodes", cache_key, episodes_by_season, ttl_seconds=3600
            )
        return episodes_by_season

    async def _find_tvmaze_show(
        self, client: httpx.AsyncClient, series: MediaCandidate
    ) -> int | None:
        if series.imdb_id:
            response = await client.get(
                f"{_TVMAZE_URL}/lookup/shows",
                params={"imdb": series.imdb_id},
                follow_redirects=False,
            )
            target = response.next_request.url if response.next_request else None
            if target and target.scheme == "https" and target.host == "api.tvmaze.com":
                match = re.fullmatch(r"/shows/(\d+)", target.path)
                if match:
                    return int(match[1])
            return None

        response = await client.get(
            f"{_TVMAZE_URL}/search/shows", params={"q": series.title}, follow_redirects=False
        )
        response.raise_for_status()
        matches = [
            show["id"]
            for item in response.json()
            if isinstance(item, dict)
            and isinstance(show := item.get("show"), dict)
            and type(show.get("id")) is int
            and str(show.get("name", "")).casefold() == series.title.casefold()
            and (
                series.release_year is None
                or str(show.get("premiered") or "")[:4] == str(series.release_year)
            )
        ]
        return matches[0] if len(matches) == 1 else None

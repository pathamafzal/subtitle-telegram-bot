"""Unit tests for query parsing and media identification."""

from __future__ import annotations

import json

import httpx
import pytest
from app.core.config import Settings
from app.providers.subdl import SubDLProvider
from app.schemas.media import MediaType
from app.services.media_service import MediaIdentificationService


def test_parse_movie_with_year(test_settings: Settings) -> None:
    svc = MediaIdentificationService(test_settings)
    parsed = svc.parse_query("Interstellar 2014")
    assert parsed.clean_title == "Interstellar"
    assert parsed.release_year == 2014
    assert parsed.season is None
    assert parsed.episode is None


def test_parse_series_sxxexx(test_settings: Settings) -> None:
    svc = MediaIdentificationService(test_settings)
    parsed = svc.parse_query("Breaking Bad S02E03")
    assert parsed.clean_title == "Breaking Bad"
    assert parsed.media_type == MediaType.TV
    assert parsed.season == 2
    assert parsed.episode == 3


@pytest.mark.parametrize(
    ("query", "title", "season", "episode"),
    [
        ("Stranger Things s2", "Stranger Things", 2, None),
        ("Stranger Things season2", "Stranger Things", 2, None),
        ("Stranger Things season-02 ep.5", "Stranger Things", 2, 5),
        ("Stranger Things ep2", "Stranger Things", None, 2),
        ("Stranger Things Episode 2 Season 1", "Stranger Things", 1, 2),
        ("چيزهای عجيب فصل۲ قسمت ۳", "چیزهای عجیب", 2, 3),
        ("بازي تاج و تخت اپیزود ٥", "بازی تاج و تخت", None, 5),
    ],
)
def test_parse_season_and_episode_aliases(
    test_settings: Settings, query: str, title: str, season: int | None, episode: int | None
) -> None:
    service = MediaIdentificationService(test_settings)
    parsed = service.parse_query(query)
    assert (parsed.clean_title, parsed.season, parsed.episode) == (title, season, episode)
    assert parsed.media_type == MediaType.TV
    assert service.parse_series_coordinates(query) is None


def test_parse_standalone_coordinates(test_settings: Settings) -> None:
    service = MediaIdentificationService(test_settings)
    assert service.parse_series_coordinates("season2") == (2, None)
    assert service.parse_series_coordinates("ep2") == (None, 2)
    assert service.parse_series_coordinates("فصل ۲ قسمت ۳") == (2, 3)


async def test_persian_title_uses_wikidata_when_subdl_has_no_alias(test_settings: Settings) -> None:
    subdl_queries = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.wikidata.org":
            if request.url.params["action"] == "wbsearchentities":
                assert request.url.params["search"] == "دکتر استرنج"
                return httpx.Response(200, json={"search": [{"id": "Q18406872"}]})
            statement = {"mainsnak": {"datavalue": {"value": "tt1211837"}}}
            return httpx.Response(
                200, json={"entities": {"Q18406872": {"claims": {"P345": [statement]}}}}
            )
        query = request.url.params["q"]
        subdl_queries.append(query)
        if query == "دکتر استرنج":
            return httpx.Response(200, json={"results": []})
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "sd_id": "sd101",
                        "name": "Doctor Strange",
                        "type": "movie",
                        "year": 2016,
                        "imdb_id": "tt1211837",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = SubDLProvider(test_settings, http_client=client)
        service = MediaIdentificationService(test_settings, http_client=client, subdl=provider)
        matches = await service.identify_media(service.parse_query("دكتر استرنج"))

    assert subdl_queries == ["دکتر استرنج", "tt1211837"]
    assert [match.title for match in matches] == ["Doctor Strange"]
    assert matches[0].subdl_id == "sd101"


def test_parse_scene_release_filename(test_settings: Settings) -> None:
    svc = MediaIdentificationService(test_settings)
    parsed = svc.parse_query("The.Dark.Knight.2008.1080p.BluRay.x264-SPARKS.mkv")
    assert parsed.clean_title == "The Dark Knight"
    assert parsed.release_year == 2008
    assert parsed.resolution == "1080p"
    assert parsed.source_type == "bluray"
    assert parsed.codec == "x264"
    assert parsed.release_group == "SPARKS"
    assert parsed.is_filename_style is True


def test_parse_series_1x05_format(test_settings: Settings) -> None:
    svc = MediaIdentificationService(test_settings)
    parsed = svc.parse_query("Game of Thrones 1x05")
    assert parsed.clean_title == "Game of Thrones"
    assert parsed.media_type == MediaType.TV
    assert parsed.season == 1
    assert parsed.episode == 5


def test_parse_preserves_numeric_movie_title(test_settings: Settings) -> None:
    svc = MediaIdentificationService(test_settings)
    parsed = svc.parse_query("1917")
    assert parsed.clean_title == "1917"
    assert parsed.release_year is None

    parsed2 = svc.parse_query("2001 A Space Odyssey 1968")
    assert parsed2.clean_title == "2001 A Space Odyssey"
    assert parsed2.release_year == 1968


def test_parse_imdb_id(test_settings: Settings) -> None:
    svc = MediaIdentificationService(test_settings)
    parsed = svc.parse_query("tt0816692")
    assert parsed.imdb_id == "tt0816692"
    assert parsed.clean_title == "tt0816692"


@pytest.mark.asyncio
async def test_tmdb_disambiguation_returns_multiple_candidates(test_settings: Settings) -> None:
    settings = test_settings.model_copy(update={"tmdb_enabled": True})
    from pydantic import SecretStr

    settings = settings.model_copy(update={"tmdb_api_key": SecretStr("tmdb-key")})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search/multi"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 438631,
                            "media_type": "movie",
                            "title": "Dune",
                            "release_date": "2021-09-15",
                            "overview": "Paul Atreides arrives on Arrakis.",
                        },
                        {
                            "id": 841,
                            "media_type": "movie",
                            "title": "Dune",
                            "release_date": "1984-12-14",
                            "overview": "Classic adaptation.",
                        },
                    ]
                },
            )
        if "/external_ids" in request.url.path:
            imdb = "tt1160419" if "438631" in request.url.path else "tt0087182"
            return httpx.Response(200, content=json.dumps({"imdb_id": imdb}))
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    svc = MediaIdentificationService(settings, http_client=client)
    try:
        parsed = svc.parse_query("Dune")
        candidates = await svc.identify_media(parsed)
        assert len(candidates) == 2
        assert candidates[0].imdb_id == "tt1160419"
        assert candidates[1].release_year == 1984
    finally:
        await client.aclose()

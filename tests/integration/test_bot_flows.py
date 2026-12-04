"""Integration tests for Telegram bot handlers, keyboards, callbacks, and admin guards."""

from __future__ import annotations

from datetime import UTC, datetime
from xml.etree import ElementTree

import httpx
import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import TelegramMethod
from aiogram.types import CallbackQuery, Message, Update, User
from app.bot.handlers.callbacks import cb_select_episode, cb_select_media
from app.bot.handlers.search import build_results_page_text_and_markup, process_search_query
from app.core.config import Settings
from app.database.repositories.download_repository import DownloadRepository
from app.database.session import DatabaseManager
from app.main import build_container, create_dispatcher
from app.providers.base import BaseProvider
from app.providers.registry import ProviderRegistry
from app.providers.subdl import SubDLProvider
from app.schemas.media import ParsedQuery
from app.schemas.search import SearchSessionState
from app.schemas.subtitle import (
    DownloadedSubtitle,
    ProviderHealthStatus,
    SubtitleResult,
    SubtitleSearchQuery,
)
from fakeredis.aioredis import FakeRedis


def test_long_result_pages_keep_html_and_download_buttons_in_sync() -> None:
    items = [
        SubtitleResult(
            provider="subdl",
            provider_file_id=str(idx),
            title="Show",
            language="en",
            release_name="<&" * 50,
            provenance=["<&" * 40],
        )
        for idx in range(10)
    ]
    session = SearchSessionState(
        session_id="test",
        telegram_user_id=5001,
        raw_query="Show",
        parsed_query=ParsedQuery(raw_query="Show", clean_title="Show"),
        results_by_language={"en": items},
    )
    buttons: list[str] = []
    for page in range(len(items)):
        text, markup = build_results_page_text_and_markup(
            session, lang="en", page=page, per_page=10
        )
        assert len(text) <= 3950
        ElementTree.fromstring(f"<root>{text}</root>")  # noqa: S314
        callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
        buttons.extend(data for data in callbacks if data and data.startswith("dl:"))
        if f"pg:test:en:{page + 1}" not in callbacks:
            break
    assert buttons == [f"dl:test:{item.result_id}" for item in items]


class FakeBotSession(BaseSession):
    """Captures outgoing Telegram API calls without touching api.telegram.org."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict]] = []
        self.fail_upload = False

    async def make_request(  # noqa: ASYNC109
        self, bot: Bot, method: TelegramMethod, timeout: int | None = None
    ) -> object:
        payload = method.model_dump(exclude_none=True)
        self.calls.append((method.__api_method__, payload))
        if method.__api_method__ == "getMe":
            return User(id=bot.id, is_bot=True, first_name="Subhub", username="subhub_robot")
        if self.fail_upload and method.__api_method__ == "sendDocument":
            raise TelegramBadRequest(method=method, message="Simulated upload failure")
        if method.__api_method__ == "sendMessage":
            return Message.model_validate(
                {
                    "message_id": len(self.calls) + 100,
                    "date": int(datetime.now(UTC).timestamp()),
                    "chat": {"id": payload["chat_id"], "type": "private"},
                    "text": payload.get("text", ""),
                }
            ).as_(bot)
        if method.__api_method__ in {"editMessageText", "sendDocument"}:
            return Message.model_validate(
                {
                    "message_id": payload.get("message_id", 101),
                    "date": int(datetime.now(UTC).timestamp()),
                    "chat": {"id": payload["chat_id"], "type": "private"},
                    "text": payload.get("text", ""),
                }
            ).as_(bot)
        return True

    async def stream_content(  # noqa: ASYNC109
        self,
        url: str,
        headers=None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ):
        yield b""

    async def close(self) -> None:
        return None


class MockSubtitleProvider(BaseProvider):
    name = "subdl"

    def __init__(self) -> None:
        super().__init__(enabled=True)

    @property
    def is_configured(self) -> bool:
        return True

    async def search(self, query: SubtitleSearchQuery) -> list[SubtitleResult]:
        return [
            SubtitleResult(
                provider="subdl",
                provider_file_id="n1",
                title="Interstellar",
                language="fa",
                release_name="Interstellar.2014.1080p.BluRay.x264",
                resolution="1080p",
                source_type="bluray",
                downloads=10,
            ),
            SubtitleResult(
                provider="subdl",
                provider_file_id="n2",
                title="Interstellar",
                language="en",
                release_name="Interstellar.2014.1080p.BluRay.x264",
                resolution="1080p",
                source_type="bluray",
                downloads=20,
            ),
        ]

    async def download(self, result: SubtitleResult) -> DownloadedSubtitle:
        data = "1\n00:00:01,000 --> 00:00:03,000\nسلام\n".encode()
        return DownloadedSubtitle(
            provider="subdl",
            provider_file_id=result.provider_file_id,
            language=result.language,
            file_name=f"{result.release_name}.srt",
            file_format="srt",
            content=data,
            file_size_bytes=len(data),
        )

    async def health_check(self) -> ProviderHealthStatus:
        return self.build_health_snapshot(healthy=True, latency_ms=15)


def _msg_update(update_id: int, user_id: int, text: str) -> Update:
    user_obj = {
        "id": user_id,
        "is_bot": False,
        "first_name": "Tester",
        "username": "tester",
    }
    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "date": int(datetime.now(UTC).timestamp()),
                "chat": {"id": user_id, "type": "private"},
                "from": user_obj,
                "text": text,
            },
        }
    )


def _cb_update(update_id: int, user_id: int, message_id: int, data: str) -> Update:
    user_obj = {
        "id": user_id,
        "is_bot": False,
        "first_name": "Tester",
        "username": "tester",
    }
    return Update.model_validate(
        {
            "update_id": update_id,
            "callback_query": {
                "id": f"cb_{update_id}",
                "from": user_obj,
                "chat_instance": "inst1",
                "message": {
                    "message_id": message_id,
                    "date": int(datetime.now(UTC).timestamp()),
                    "chat": {"id": user_id, "type": "private"},
                    "text": "prev",
                },
                "data": data,
            },
        }
    )


async def test_ambiguous_title_waits_for_selection_and_searches_by_id(
    test_settings: Settings, db_manager: DatabaseManager, fake_redis: FakeRedis
) -> None:
    requests: list[httpx.Request] = []
    episode_requests: list[httpx.Request] = []

    def handle_subdl(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.tvmaze.com":
            episode_requests.append(request)
            if request.url.path == "/lookup/shows":
                assert request.url.params["imdb"] == "tt4574334"
                return httpx.Response(
                    301, headers={"Location": "https://api.tvmaze.com/shows/2993"}
                )
            assert request.url.path == "/shows/2993/episodes"
            return httpx.Response(
                200,
                json=[
                    {"season": 1, "number": 1},
                    *({"season": 2, "number": number} for number in range(1, 17)),
                ],
            )

        requests.append(request)
        if request.url.path.endswith("/movies/search"):
            series = {
                "sd_id": "sd102",
                "name": "Stranger Things",
                "type": "tv",
                "year": 2016,
                "imdb_id": "tt4574334",
            }
            movie = {"sd_id": "sd101", "name": "Doctor Strange", "type": "movie", "year": 2016}
            choices = [series] if request.url.params.get("type") == "tv" else [movie, series]
            return httpx.Response(200, json={"results": choices})
        return httpx.Response(200, json={"subtitles": []})

    fake_session = FakeBotSession()
    bot = Bot(token=test_settings.bot_token.get_secret_value(), session=fake_session)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_subdl)) as client:
        registry = ProviderRegistry([SubDLProvider(test_settings, http_client=client)])
        container = build_container(
            test_settings, db=db_manager, redis_client=fake_redis, registry=registry
        )
        container.media_service._http_client = client
        message = _msg_update(1, 5001, "strange").message
        assert message is not None
        await process_search_query(message.as_(bot), "strange", container)

        assert len(requests) == 1
        assert requests[0].url.params["q"] == "strange"
        keyboard = fake_session.calls[-1][1]["reply_markup"]["inline_keyboard"]
        assert keyboard[0][0]["text"] == "Doctor Strange (2016) · Movie"
        assert keyboard[1][0]["text"] == "Stranger Things (2016) · Series"

        choice = keyboard[1][0]["callback_data"]
        callback = _cb_update(2, 5001, 101, choice).callback_query
        assert callback is not None
        await cb_select_media(
            CallbackQuery.model_validate(callback.model_dump(), context={"bot": bot}), container
        )
        assert len(requests) == 1
        assert len(episode_requests) == 2
        season_buttons = fake_session.calls[-1][1]["reply_markup"]["inline_keyboard"][0]
        assert [button["text"] for button in season_buttons] == ["Season 1", "Season 2"]

        async def choose(data: str) -> dict:
            action = _cb_update(3, 5001, 101, data).callback_query
            assert action is not None
            await cb_select_episode(
                CallbackQuery.model_validate(action.model_dump(), context={"bot": bot}), container
            )
            return fake_session.calls[-1][1]

        payload = await choose(season_buttons[1]["callback_data"])
        buttons = [button for row in payload["reply_markup"]["inline_keyboard"] for button in row]
        assert "Episode 12" in [button["text"] for button in buttons]
        assert "Episode 13" not in [button["text"] for button in buttons]
        next_page = next(button["callback_data"] for button in buttons if button["text"] == "Next")
        payload = await choose(next_page)
        episode = payload["reply_markup"]["inline_keyboard"][0][0]
        assert episode["text"] == "Episode 13"
        assert len(requests) == 1
        result = await choose(episode["callback_data"])

        assert len(requests) == 2
        assert requests[1].url.path.endswith("/subtitles/search")
        assert requests[1].url.params["sd_id"] == "sd102"
        assert requests[1].url.params["type"] == "tv"
        assert requests[1].url.params["season"] == "2"
        assert requests[1].url.params["episode"] == "13"
        assert "film_name" not in requests[1].url.params
        assert "S02E13" in result["text"]

        await process_search_query(message.as_(bot), "Stranger Things S01E01", container)
        assert len(episode_requests) == 2
        assert requests[-1].url.params["season"] == requests[-1].url.params["episode"] == "1"

        await process_search_query(message.as_(bot), "season2", container)
        assert "Choose an episode" in fake_session.calls[-1][1]["text"]
        await process_search_query(message.as_(bot), "ep2", container)
        assert requests[-1].url.params["season"] == requests[-1].url.params["episode"] == "2"
        assert "S02E02" in fake_session.calls[-1][1]["text"]

        await process_search_query(message.as_(bot), "Stranger Things ep2", container)
        assert "Which season is episode 2 from?" in fake_session.calls[-1][1]["text"]
        matching_seasons = fake_session.calls[-1][1]["reply_markup"]["inline_keyboard"][0]
        assert [button["text"] for button in matching_seasons] == ["Season 2"]
        result = await choose(matching_seasons[0]["callback_data"])
        assert "S02E02" in result["text"]


@pytest.mark.asyncio
async def test_full_bot_search_language_download_and_admin_flows(
    test_settings: Settings, db_manager: DatabaseManager, fake_redis: FakeRedis
) -> None:
    session = FakeBotSession()
    bot = Bot(
        token=test_settings.bot_token.get_secret_value(),
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    registry = ProviderRegistry([MockSubtitleProvider()])
    container = build_container(
        test_settings,
        db=db_manager,
        redis_client=fake_redis,
        registry=registry,
    )
    dp = create_dispatcher(container)

    # 1. /start
    await dp.feed_update(bot, _msg_update(1, 5001, "/start"))
    prompt = session.calls[-1][1]
    assert "Choose your bot language" in prompt["text"]
    options = prompt["reply_markup"]["inline_keyboard"][0]
    await dp.feed_update(bot, _cb_update(11, 5001, 101, options[1]["callback_data"]))
    assert "Welcome to Subhub" in session.calls[-1][1]["text"]
    assert await container.user_service.get_interface_language(5001) == "en"

    # 2. Text search query -> loading -> language choice keyboard
    session.calls.clear()
    await dp.feed_update(bot, _msg_update(2, 5001, "Interstellar 2014"))
    edit_calls = [p for m, p in session.calls if m == "editMessageText"]
    assert edit_calls
    kb = edit_calls[-1]["reply_markup"]["inline_keyboard"]
    fa_cb = kb[0][0]["callback_data"]
    assert fa_cb.startswith("lng:")
    assert len(fa_cb.encode("utf-8")) <= 64

    # 3. Choose Persian -> shows results list + download button
    session.calls.clear()
    await dp.feed_update(bot, _cb_update(3, 5001, 101, fa_cb))
    edit_calls = [p for m, p in session.calls if m == "editMessageText"]
    assert "Persian Subtitles" in edit_calls[-1]["text"]
    dl_cb = edit_calls[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert dl_cb.startswith("dl:")

    # 4. Download button -> delivers Telegram document
    session.calls.clear()
    await dp.feed_update(bot, _cb_update(4, 5001, 101, dl_cb))
    doc_calls = [p for m, p in session.calls if m == "sendDocument"]
    assert len(doc_calls) == 1
    assert "Persian" in doc_calls[0]["caption"]

    session.fail_upload = True
    await dp.feed_update(bot, _cb_update(8, 5001, 101, dl_cb))
    assert any(
        method == "sendMessage" and "Telegram couldn’t send it" in payload["text"]
        for method, payload in session.calls
    )
    async with db_manager.session() as db_session:
        downloads = DownloadRepository(db_session)
        assert await downloads.count_downloads(status="completed") == 1
        assert await downloads.count_downloads(status="delivery_failed") == 1

    # 5. Expired callback handled gracefully
    session.calls.clear()
    await dp.feed_update(bot, _cb_update(5, 5001, 101, "dl:expired123:r0"))
    ans_calls = [p for m, p in session.calls if m == "answerCallbackQuery"]
    assert ans_calls and "expired" in ans_calls[0]["text"].lower()

    # 6. Non-admin cannot access /admin_stats; admin (999999) can
    session.calls.clear()
    await dp.feed_update(bot, _msg_update(6, 5001, "/admin_stats"))
    assert not any(
        m == "sendMessage" and "System Statistics" in p["text"] for m, p in session.calls
    )

    await dp.feed_update(bot, _msg_update(7, 999999, "/admin_stats"))
    assert any(m == "sendMessage" and "System Statistics" in p["text"] for m, p in session.calls)

    await dp.feed_update(bot, _msg_update(12, 5001, "/ui_language"))
    switch = session.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    await dp.feed_update(bot, _cb_update(13, 5001, 101, switch))
    assert "به ساب‌هاب خوش اومدی" in session.calls[-1][1]["text"]
    assert await container.user_service.get_preferred_languages(5001) == ["fa", "en"]
    await dp.feed_update(bot, _msg_update(14, 5001, "/help"))
    assert "راهنمای ساب‌هاب" in session.calls[-1][1]["text"]

    inline_update = {
        "update_id": 15,
        "inline_query": {
            "id": "test-inline",
            "from": {"id": 5001, "is_bot": False, "first_name": "Tester"},
            "query": "Interstellar 2014",
            "offset": "",
        },
    }
    await dp.feed_update(bot, Update.model_validate(inline_update))
    method, answer = session.calls[-1]
    assert method == "answerInlineQuery"
    assert answer["is_personal"] is True
    card = answer["results"][0]
    assert card["description"] == "اشتراک‌گذاری لینک زیرنویس"
    link = card["reply_markup"]["inline_keyboard"][0][0]["url"]
    assert link.startswith("https://t.me/subhub_robot?start=in_")
    ticket = link.split("=", 1)[1]

    # A recipient of the shared card can choose their own language and continue the search.
    await dp.feed_update(bot, _msg_update(16, 5002, f"/start {ticket}"))
    onboarding = session.calls[-1][1]["reply_markup"]["inline_keyboard"][0][1]["callback_data"]
    assert onboarding.endswith(ticket)
    await dp.feed_update(bot, _cb_update(17, 5002, 101, onboarding))
    assert await container.user_service.get_interface_language(5002) == "en"
    assert "Choose a subtitle language" in session.calls[-1][1]["text"]

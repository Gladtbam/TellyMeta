"""影视竞猜：每部影片机会均等，不重复最近的题，也不能用 NSFW 内容出题。"""

import asyncio
import io
import json
import random
import re
from collections import Counter
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from PIL import Image

from clients.emby_client import EmbyClient
from clients.jellyfin_client import JellyfinClient
from core.database import async_session
from models.orm import GameType, ServerInstance
from repositories.config_repo import ConfigRepository
from services.game_service import GameService
from services.games import library
from services.games.quiz_media import QuizMediaCandidate, pick_quiz_media_candidate
from tests.support import AppEnv


def make_image() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buffer, "JPEG")
    return buffer.getvalue()


IMAGE = make_image()


class Shelf:
    """模拟的媒体服务器，``libraries`` 为媒体库名称到影片列表。"""

    def __init__(self, server_id: int, kind: str, **libraries: int | list[str]) -> None:
        self.libraries = {
            name: [
                {
                    "Id": f"{server_id}-{name}-{index}",
                    "Name": title,
                    "Type": "Movie",
                    "ParentId": name,
                    "Path": f"/media/{name}/{title}.mkv",
                    "ProductionYear": 1950 + index,
                }
                for index, title in enumerate(
                    titles
                    if isinstance(titles, list)
                    else [f"{name}{number}" for number in range(titles)]
                )
            ]
            for name, titles in libraries.items()
        }
        self.server = ServerInstance(
            id=server_id,
            name=f"{kind}{server_id}",
            server_type=kind,
            url="http://media.test",
            api_key="key",
            is_enabled=True,
        )
        self.is_library_list_broken = False
        self.broken_images: set[str] = set()
        self.images: dict[str, bytes] = {}
        self.delay = 0.0
        client = EmbyClient if kind == "emby" else JellyfinClient
        self.client = client(
            httpx2.AsyncClient(
                base_url="http://media.test",
                transport=httpx2.MockTransport(self.handle),
            ),
            "key",
        )

    def item(self, library: str, index: int) -> dict[str, Any]:
        return self.libraries[library][index]

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(self.delay)
        path = request.url.path
        if "VirtualFolders" in path:
            if self.is_library_list_broken:
                return httpx2.Response(500)
            folders = [
                {"ItemId": name, "Name": name, "Locations": [f"/media/{name}"]}
                for name in self.libraries
            ]
            is_page = path.endswith("/Query")
            return httpx2.Response(200, json={"Items": folders} if is_page else folders)
        if image := re.fullmatch(r"/Items/(.+)/Images/\w+", path):
            content = self.images.get(image[1], IMAGE)
            if image[1] in self.broken_images:
                content = b"broken"
            return httpx2.Response(
                200, content=content, headers={"content-type": "image/jpeg"}
            )
        assert path == "/Items", path
        params = request.url.params
        found = [
            item
            for name, items in self.libraries.items()
            if params.get("ParentId", name) == name
            for item in items
            if params.get("Ids", item["Id"]) == item["Id"]
        ]
        if params.get("SortBy") == "Random":
            random.shuffle(found)
        page = found[: int(params.get("Limit", len(found)))]
        return httpx2.Response(
            200, json={"Items": page, "TotalRecordCount": len(found)}
        )


async def pick(*shelves: Shelf, **options: Any) -> QuizMediaCandidate | None:
    return await pick_quiz_media_candidate(
        servers=[shelf.server for shelf in shelves],
        media_clients={shelf.server.id: shelf.client for shelf in shelves},
        **options,
    )


async def play(*shelves: Shelf, rounds: int) -> list[str]:
    """连续出题并记住出过的影片，返回依次出现的片名。"""
    recent: list[list[str]] = []
    titles = []
    for _ in range(rounds):
        question = await pick(*shelves, recent_titles=recent)
        assert question is not None
        recent.insert(0, question.accepted_titles)
        titles.append(question.title)
    return titles


async def test_small_library_is_not_overused():
    """两台服务器、大小悬殊的媒体库，每部影片被抽中的机会应当相同。"""
    shelves = (
        Shelf(1, "emby", 大库=180, 小库=2),
        Shelf(2, "jellyfin", 迷你=2),
    )
    seen = Counter[str]()
    for _ in range(150):
        question = await pick(*shelves)
        assert question is not None
        seen[question.item_id.split("-")[1]] += 1
    assert seen["大库"] > 130, seen


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
async def test_no_repeat_until_everything_was_asked(kind: str):
    titles = await play(Shelf(1, kind, 电影=9, 剧集=3), rounds=24)
    assert len(set(titles[:12])) == 12
    assert titles[12:] == titles[:12], "全部出过后从最久没出的开始"


async def test_unasked_film_is_found_among_many_asked_ones():
    """影片大多出过时，也要能找到剩下的那一部。"""
    shelf = Shelf(1, "emby", 电影=120)
    recent = [[f"电影{number}"] for number in range(119)]
    for _ in range(5):
        question = await pick(shelf, recent_titles=recent)
        assert question is not None and question.title == "电影119"


async def test_same_film_elsewhere_counts_as_asked():
    """同一部影片在另一台服务器上可能只有外文片名，标点与大小写也可能不同。"""
    emby = Shelf(1, "emby", 电影=["星际穿越"])
    emby.item("电影", 0)["OriginalTitle"] = "Interstellar"
    jellyfin = Shelf(2, "jellyfin", 电影=["INTERSTELLAR", "盗梦空间"])
    for _ in range(10):
        titles = await play(emby, jellyfin, rounds=2)
        assert "盗梦空间" in titles, titles


async def test_nsfw_content_is_never_used():
    shelf = Shelf(1, "emby", 电影=3, 成人=50)
    shelf.server.nsfw_library_ids = "成人"
    # 普通媒体库里混入了 NSFW 目录中的文件
    shelf.item("电影", 0)["Path"] = "/media/成人/a.mkv"
    shelf.item("电影", 1)["ParentId"] = "私密"
    shelf.server.nsfw_sub_library_ids = "私密"
    for _ in range(10):
        question = await pick(shelf)
        assert question is not None and question.title == "电影2"

    shelf.is_library_list_broken = True
    assert await pick(shelf) is None, "分不清哪些是 NSFW 时不能出题"
    shelf.server.nsfw_library_ids = shelf.server.nsfw_sub_library_ids = ""
    assert await pick(shelf) is not None


async def test_unusable_servers_and_images_are_skipped(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(library, "_LIST_TIMEOUT_SECONDS", 0.2)
    slow = Shelf(1, "emby", 电影=500)
    slow.delay = 5
    good = Shelf(2, "emby", 电影=3)
    good.broken_images = {"2-电影-0", "2-电影-1"}
    question = await pick(slow, good)
    assert question is not None and question.item_id == "2-电影-2"
    assert await pick(slow, good, allowed_server_ids=[1]) is None
    good.broken_images.add("2-电影-2")
    assert await pick(good) is None


async def test_question_includes_aliases_and_details():
    shelf = Shelf(1, "emby", 剧集=["怪奇物语"])
    shelf.item("剧集", 0).update(
        Type="Series",
        OriginalTitle="Stranger Things",
        ProductionYear=2016,
        ProviderIds={"Tmdb": "66732"},
        People=[{"Name": "甲"}, {"Name": "甲"}, {"Name": "乙"}],
    )

    class Tmdb:
        async def get_tv_series_details(self, tmdb_id: int) -> Any:
            assert tmdb_id == 66732
            return SimpleNamespace(name="怪奇物語", original_name="Stranger Things")

    question = await pick(shelf, tmdb_client=Tmdb())
    assert question is not None
    assert question.accepted_titles == ["怪奇物语", "Stranger Things", "怪奇物語"]
    assert (question.media_type_label, question.year) == ("剧集", 2016)
    assert question.people == ["甲", "乙"]


async def test_rounds_remember_earlier_questions(env: AppEnv):
    """每局的记录存在数据库中，重启后也不会重复。"""
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_CHAT_DROP_GAMES] = "true"
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_POINTS] = "true"
    server_id = await env.add_server(name="Emby")
    shelf = Shelf(server_id, "emby", 电影=6)
    env.app.state.media_clients[server_id] = shelf.client

    titles = []
    for _ in range(6):
        async with async_session() as session:
            service = GameService(env.app, session)
            started, message, game = await service.start_round(
                requested_type=GameType.QUIZ,
                trigger_source="manual",
                topic_id=None,
                triggered_by_user_id=1,
            )
            assert started and game is not None, message
            titles.append(json.loads(game.state_json)["title"])
            await service.cancel_active_round(1)
    assert len(set(titles)) == 6

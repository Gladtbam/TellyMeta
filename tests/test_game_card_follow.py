"""小游戏的卡片跟随聊天：被新消息刷走时移到底部，群里始终只有一张。"""

import asyncio
import io
import json
from collections.abc import AsyncIterator
from itertools import pairwise
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from PIL import Image
from sqlalchemy import update
from telethon.errors import ChatWriteForbiddenError, MessageDeleteForbiddenError
from telethon.tl.types import (
    MessageEntityBold,
    MessageEntityBotCommand,
    MessageMediaPhoto,
    MessageReplyHeader,
    PeerChannel,
)

from core.database import async_session
from core.time_utils import utc_now
from models.orm import GameRound, GameType
from repositories.config_repo import ConfigRepository
from services.game_service import GameService
from services.games import follow
from services.games.common import get_or_create_chat_drop_state
from tests.support import AppEnv, login, wait_until
from tests.test_group_filter import ADMIN, LINKED, MEMBER, OTHER, Group
from tests.test_quiz import Shelf

FOLLOW = 5


class Cards:
    """群里的游戏卡片，``shown`` 为仍然存在的消息。"""

    def __init__(self) -> None:
        self.shown: dict[int, dict[str, Any]] = {}
        self.sent: list[dict[str, Any]] = []
        self.edits = 0
        self.failures = 0
        self.send_error: Exception | None = None
        self.delete_error: Exception | None = None

    async def send_message(self, chat_id: int, text: str, **options: Any) -> Any:
        if self.send_error:
            self.failures += 1
            if file := options.get("file"):
                file.read()  # 上传后才失败
            raise self.send_error
        file = options.pop("file", None)
        card = {**options, "chat_id": chat_id, "text": text, "image": _read(file)}
        self.sent.append(card)
        self.shown[len(self.sent)] = card
        return SimpleNamespace(id=len(self.sent))

    async def edit_message(
        self, _chat: int, message_id: int, text: str, **options: Any
    ) -> None:
        card = self.shown[message_id]
        self.edits += 1
        card["text"] = text
        if options.get("clear_buttons"):
            card["buttons"] = None
        elif options.get("buttons"):
            card["buttons"] = options["buttons"]
        if options.get("file"):
            card["image"] = _read(options["file"])

    async def delete_messages(self, _chat: int, message_ids: list[int]) -> None:
        if self.delete_error:
            raise self.delete_error
        for message_id in message_ids:
            del self.shown[message_id]

    @property
    def only(self) -> dict[str, Any]:
        [card] = self.shown.values()
        return card


def _read(file: Any) -> bytes | None:
    if file is None:
        return None
    assert file.name.endswith((".jpg", ".png"))
    data = file.read()
    assert data, "图片已读到末尾，会上传空文件"
    return data


def sharpness(image: bytes) -> float:
    """相邻像素的平均差别；越模糊越小。"""
    with Image.open(io.BytesIO(image)) as picture:
        gray = picture.convert("L")
        width, pixels = gray.width, list(gray.tobytes())
    return sum(
        abs(left - right)
        for index, (left, right) in enumerate(pairwise(pixels))
        if (index + 1) % width
    ) / len(pixels)


class Room(Group):
    """主群，其中可以进行小游戏。"""

    cards: Cards

    async def service(self, method: str, *args: Any, **kwargs: Any) -> Any:
        async with async_session() as session:
            return await getattr(GameService(self.env.app, session), method)(
                *args, **kwargs
            )

    async def start(self, game: GameType, topic_id: int | None = None) -> GameRound:
        started, message, round_obj = await self.service(
            "start_round",
            game,
            trigger_source="manual",
            topic_id=topic_id,
            triggered_by_user_id=ADMIN,
        )
        assert started, message
        return round_obj

    async def chat(self, count: int = FOLLOW, **fields: Any) -> None:
        for index in range(count):
            await self.say("聊天", sender=(MEMBER, OTHER)[index % 2], **fields)
        await self.env.settle()


@pytest.fixture
async def room(
    env: AppEnv, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Room]:
    await env.add_user(ADMIN, is_admin=True)
    await env.add_user(MEMBER, OTHER, score=100)
    # 只跳过清理指令前的等待；替换整个 asyncio.sleep 会让移动的间隔失效
    monkeypatch.setattr("bot.system.asyncio", SimpleNamespace(sleep=AsyncMock()))
    monkeypatch.setattr("bot.utils._delayed_delete", AsyncMock())
    monkeypatch.setattr(follow, "_MOVE_INTERVAL_SECONDS", 0.0)
    for key in (
        ConfigRepository.KEY_ENABLE_CHAT_DROP_GAMES,
        ConfigRepository.KEY_ENABLE_POINTS,
    ):
        ConfigRepository.cache[key] = "true"
    ConfigRepository.cache["game:card_follow_messages"] = str(FOLLOW)
    ConfigRepository.cache["points:spam_threshold"] = "1000"
    room = Room(env, api)
    room.cards = Cards()
    for name in ("send_message", "edit_message", "delete_messages"):
        monkeypatch.setattr(
            env.telegram, name, getattr(room.cards, name), raising=False
        )
    yield room
    await env.settle()


async def add_quiz(room: Room) -> None:
    server_id = await room.env.add_server(name="Emby")
    shelf = Shelf(server_id, "emby", 电影=["流浪地球"])
    image = Image.effect_noise((200, 120), 90).convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, "JPEG")
    shelf.client.get_item_image = AsyncMock(return_value=buffer.getvalue())  # type: ignore[method-assign]
    room.env.app.state.media_clients[server_id] = shelf.client


# ------------------------------------------------------------------ 进行中


@pytest.mark.parametrize("game", list(GameType))
async def test_card_moves_below_the_chat(room: Room, game: GameType):
    await add_quiz(room)
    await room.start(game)
    first = dict(room.cards.only)
    assert not first.get("silent")

    await room.chat(FOLLOW - 1)
    assert len(room.cards.sent) == 1
    await room.chat(1)

    assert len(room.cards.sent) == 2
    moved = room.cards.only
    assert moved.pop("silent") is True, "移动时不能再次提醒成员"
    assert moved == first, "文字、按钮和图片都不变"
    assert (moved["image"] is not None) == (game in {GameType.QUIZ, GameType.SUDOKU})

    await room.chat()
    await room.chat()
    assert len(room.cards.sent) == 4 and len(room.cards.shown) == 1


async def test_moved_card_shows_the_current_progress(room: Room):
    round_obj = await room.start(GameType.BOMB)
    bomb = json.loads(round_obj.state_json)["bomb"]
    guess = 40 if bomb > 50 else 60
    await room.say(str(guess))
    await room.chat()
    low, high = (41, 100) if bomb > 50 else (1, 59)
    assert f"{low} ~ {high}" in room.cards.only["text"]

    # 移动后继续更新的是新卡片
    room.env.app.state.chat_drop_state.last_card_edit_at.clear()
    guess = 45 if bomb > 50 else 55
    await room.say(str(guess), sender=OTHER)
    low, high = (46, 100) if bomb > 50 else (1, 54)
    assert f"{low} ~ {high}" in room.cards.only["text"]


async def test_only_messages_in_the_same_topic_count(room: Room):
    await room.start(GameType.CHEST, topic_id=70)
    topic = {"reply_to": MessageReplyHeader(reply_to_msg_id=70, forum_topic=True)}
    other = {"reply_to": MessageReplyHeader(reply_to_msg_id=80, forum_topic=True)}
    await room.chat(FOLLOW * 2, **other)
    await room.chat(FOLLOW * 2)
    assert len(room.cards.sent) == 1
    await room.chat(FOLLOW, **topic)
    assert len(room.cards.sent) == 2
    assert room.cards.only["reply_to"] == 70, "仍在原来的话题里"


async def test_every_message_that_stays_counts(room: Room):
    """没有文字的图片、贴纸，以及以频道身份发言，同样会刷走卡片；指令随后会被清理。"""
    await room.start(GameType.CHEST)
    bold = [MessageEntityBold(0, 5), MessageEntityBotCommand(0, 5)]
    for _ in range(FOLLOW):
        await room.say("/help")
        await room.say("/help", entities=bold)
    await room.env.settle()
    assert len(room.cards.sent) == 1

    for _ in range(FOLLOW - 1):
        await room.say("", media=MessageMediaPhoto())
    await room.say("公告", sender=PeerChannel(LINKED))
    await room.env.settle()
    assert len(room.cards.sent) == 2


async def test_removed_messages_do_not_count(room: Room):
    await room.configure(blocked_keywords="加微信")
    await room.start(GameType.CHEST)
    for _ in range(FOLLOW * 2):
        await room.say("加微信")
    await room.env.settle()
    assert len(room.cards.sent) == 1


async def test_busy_chat_moves_the_card_once_per_interval(
    room: Room, monkeypatch: pytest.MonkeyPatch
):
    """聊天很快时只移动一次；聊天停下后也会移动，不必等下一条消息。"""
    monkeypatch.setattr(follow, "_MOVE_INTERVAL_SECONDS", 0.4)
    await room.start(GameType.CHEST)
    for index in range(FOLLOW * 4):
        await room.say("快", sender=(MEMBER, OTHER)[index % 2])
    assert len(room.cards.sent) == 1, "距离开局还不到间隔时间"
    await room.env.settle()
    assert len(room.cards.sent) == 2
    assert get_or_create_chat_drop_state(room.env.app).messages_below_card == 0


async def test_zero_keeps_the_card_in_place(room: Room):
    ConfigRepository.cache["game:card_follow_messages"] = "0"
    await room.start(GameType.CHEST)
    await room.say("聊天")
    assert not get_or_create_chat_drop_state(room.env.app).is_card_moving
    await room.chat(50)
    await room.service("cancel_active_round", ADMIN)
    assert len(room.cards.sent) == 1 and "已被管理员取消" in room.cards.only["text"]


async def test_round_that_ends_while_waiting_is_not_moved(
    room: Room, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(follow, "_MOVE_INTERVAL_SECONDS", 0.3)
    await room.start(GameType.CHEST)
    for _ in range(FOLLOW):
        await room.say("快")
    await room.service("cancel_active_round", ADMIN)
    await room.start(GameType.BOMB)
    await room.env.settle()
    assert len(room.cards.sent) == 3, "两局开局各一条，加上第一局的结果"


async def test_expired_round_is_left_to_the_settlement(room: Room):
    await room.start(GameType.CHEST)
    async with async_session() as session:
        await session.execute(update(GameRound).values(expires_at=utc_now()))
        await session.commit()
    await room.chat()
    assert len(room.cards.sent) == 1


# ------------------------------------------------------------------ 线索与结果


async def test_result_appears_below_the_chat(room: Room):
    """在底部公布结果，删除旧卡片；下面只有几条消息时在原处更新。"""
    for count, expected in ((3, 1), (4, 2)):
        room.cards.sent.clear()
        room.cards.shown.clear()
        await room.start(GameType.CHEST)
        await room.chat(count)
        await room.service("cancel_active_round", ADMIN)
        assert len(room.cards.sent) == expected
        assert "已被管理员取消" in room.cards.only["text"]
        assert not room.cards.only["buttons"]


async def test_quiz_clues_and_answer_appear_below_the_chat(room: Room):
    await add_quiz(room)
    ConfigRepository.cache["game:quiz_max_attempts"] = "50"  # 竞猜时聊天也算作答
    round_obj = await room.start(GameType.QUIZ)
    images = [room.cards.only["image"]]
    for stage in (2, 3):
        await room.chat(4)
        await room.service("advance_quiz_stage", round_obj.id, stage)
        assert len(room.cards.sent) == stage
        images.append(room.cards.only["image"])
    await room.chat(3)
    await room.say("流浪地球", sender=OTHER)
    await room.env.settle()

    assert len(room.cards.sent) == 4
    assert room.cards.only["silent"] is True
    assert "率先猜中" in room.cards.only["text"]
    images.append(room.cards.only["image"])
    first, second, third, answer = map(sharpness, images)
    assert first < second == third < answer, "每条线索更清晰，最后公布原图"


async def test_quiz_clues_are_updated_in_place_when_visible(room: Room):
    await add_quiz(room)
    round_obj = await room.start(GameType.QUIZ)
    before = sharpness(room.cards.only["image"])
    await room.service("advance_quiz_stage", round_obj.id, 2)
    await room.service("advance_quiz_stage", round_obj.id, 3)
    assert len(room.cards.sent) == 1 and room.cards.edits == 2
    assert sharpness(room.cards.only["image"]) > before


async def test_sudoku_result_keeps_the_picture(room: Room):
    await room.start(GameType.SUDOKU)
    await room.chat(4)
    await room.service("cancel_active_round", ADMIN)
    assert len(room.cards.sent) == 2
    assert room.cards.only["image"] == room.cards.sent[0]["image"]


# ------------------------------------------------------------------ 出错


@pytest.mark.parametrize("error", [ChatWriteForbiddenError(None), ConnectionError()])
async def test_card_stays_when_it_cannot_be_resent(room: Room, error: Exception):
    await add_quiz(room)
    await room.start(GameType.QUIZ)
    room.cards.send_error = error
    await room.chat()
    assert len(room.cards.shown) == 1
    await room.service("cancel_active_round", ADMIN)
    assert "已被管理员取消" in room.cards.only["text"]
    assert room.cards.only["image"], "改为在原处更新，图片仍要完整"


async def test_failed_move_is_not_retried_for_every_message(
    room: Room, monkeypatch: pytest.MonkeyPatch
):
    await room.start(GameType.CHEST)
    state = get_or_create_chat_drop_state(room.env.app)
    state.card_sent_at -= 100
    monkeypatch.setattr(follow, "_MOVE_INTERVAL_SECONDS", 0.5)
    room.cards.send_error = ChatWriteForbiddenError(None)
    for _ in range(FOLLOW):
        await room.say("聊天")
    await wait_until(lambda: room.cards.failures > 0 and not state.is_card_moving)
    for _ in range(FOLLOW):
        await room.say("聊天")
        await asyncio.sleep(0.01)
    assert room.cards.failures == 1, "隔一段时间再试"

    await room.env.settle()
    assert room.cards.failures == 2, "等待期间的每条消息不会各试一次"
    room.cards.send_error = None
    await room.chat(1)
    assert len(room.cards.sent) == 2


async def test_old_card_that_cannot_be_deleted(room: Room):
    """旧卡片没能删除时，之后仍更新新卡片。"""
    await room.start(GameType.CHEST)
    room.cards.delete_error = MessageDeleteForbiddenError(None)
    await room.chat()
    assert len(room.cards.shown) == 2
    await room.chat(4)
    await room.service("cancel_active_round", ADMIN)
    assert ["已被管理员取消" in card["text"] for card in room.cards.sent] == [
        False,
        False,
        True,
    ]


async def test_setting_is_saved_through_the_mini_app(
    room: Room, api: httpx2.AsyncClient
):
    ConfigRepository.cache.pop("game:card_follow_messages")
    url, headers = "/api/settings/system/games", login(ADMIN)
    body = (await api.get(url, headers=headers)).json()
    assert body["card_follow_messages"] == 10
    for value, is_valid in ((0, True), (20, True), (-1, False), (201, False)):
        response = await api.post(
            url, json=body | {"card_follow_messages": value}, headers=headers
        )
        assert response.is_success == is_valid
    assert (await api.get(url, headers=headers)).json()["card_follow_messages"] == 20

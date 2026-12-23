"""求片审核：卡片投递到路由的全部目标，处理后逐张更新。"""

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from sqlalchemy import update
from telethon import events

from bot.media import request_approve_by_id_handler, request_deny_handler
from clients.radarr_client import RadarrClient
from core.database import async_session
from models.orm import LibraryBinding, MediaRequest, TelegramUser
from repositories.config_repo import ConfigRepository
from repositories.request_repo import RequestRepository
from services.notification_renderer import EffectiveEconomyContext
from services.notification_service import NotificationService
from services.request_service import RequestService, sync_request_topic_card_status
from tests.support import AppEnv, login

GROUP, OTHER_GROUP = -1005, -1006
APPLICANT = 9
MOVIE = {"title": "Dune", "tmdbId": 5, "year": 2021}


class RequestDesk:
    """一台媒体服务器与一台 Radarr，管理员 1、2、3 负责审核。"""

    def __init__(self, env: AppEnv, http: httpx2.AsyncClient) -> None:
        self.env = env
        self.http = http
        self.media_id = 0
        self.arr_id = 0
        self.radarr_down = False
        self.added: list[Any] = []

    async def setup(self) -> None:
        self.media_id = await self.env.add_server(
            name="media", allow_request=True, request_points_mode="fixed"
        )
        self.arr_id = await self.env.add_server(name="radarr", server_type="radarr")
        self.env.app.state.radarr_clients[self.arr_id] = RadarrClient(
            httpx2.AsyncClient(
                base_url="http://radarr.test",
                transport=httpx2.MockTransport(self._radarr),
            ),
            "key",
        )
        async with async_session() as session:
            session.add(
                LibraryBinding(
                    library_name="Movies",
                    arr_id=self.arr_id,
                    media_id=self.media_id,
                    quality_profile_id=1,
                    root_folder="/movies",
                )
            )
            await session.commit()

    def _radarr(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            if self.radarr_down:
                return httpx2.Response(400, json={"message": "disk full"})
            self.added.append(json.loads(request.content))
            return httpx2.Response(201, json=MOVIE | {"id": 77})
        lookup = request.url.path.endswith("/lookup")
        return httpx2.Response(200, json=[MOVIE] if lookup else [])

    async def route(self, target: str, *admin_ids: int, **fields: Any) -> None:
        body = {
            "scope_type": "server",
            "server_id": self.arr_id,
            "category": "media_request",
            "target_type": target,
            "admin_ids": list(admin_ids),
            **fields,
        }
        url = "/api/settings/notification_routes"
        response = await self.http.put(url, json=body, headers=login(1))
        assert response.status_code == 200, response.text

    async def submit(self, cost: int = 10) -> Any:
        async with async_session() as session:
            return await RequestService(self.env.app, session).submit_final_request(
                APPLICANT, self.media_id, "Movies", 5, cost
            )

    async def call(self, method: str, *args: Any) -> Any:
        async with async_session() as session:
            return await getattr(RequestService(self.env.app, session), method)(*args)

    async def request(self) -> MediaRequest:
        async with async_session() as session:
            request = await RequestRepository(session).get_by_id(1)
            assert request is not None
            return request

    async def score(self) -> int:
        async with async_session() as session:
            user = await session.get(TelegramUser, APPLICANT)
            assert user is not None
            return user.score

    async def press(self, action: str, admin_id: int) -> SimpleNamespace:
        """模拟管理员点击卡片上的按钮，返回回调事件供检查。"""
        handler = {
            "approve": request_approve_by_id_handler,
            "deny": request_deny_handler,
        }[action]
        event = SimpleNamespace(
            sender_id=admin_id,
            pattern_match=SimpleNamespace(group=lambda _index: b"1"),
            get_sender=AsyncMock(
                return_value=SimpleNamespace(first_name=f"admin{admin_id}")
            ),
            get_message=AsyncMock(return_value=SimpleNamespace(text="card")),
            answer=AsyncMock(),
            edit=AsyncMock(),
            reply=AsyncMock(),
        )
        await handler(self.env.app, event)  # type: ignore[arg-type]
        return event

    def cards(self) -> dict[int, int]:
        """已发出且带审批按钮的卡片：会话 ID -> 消息 ID。"""
        return {
            kwargs["chat_id"]: number
            for number, (name, _, kwargs) in enumerate(self.env.telegram.calls, 1)
            if name == "send_message" and kwargs["buttons"]
        }

    def edits(self) -> dict[tuple[int, int], str]:
        """每张卡片最后一次更新的内容，并确认按钮已移除。"""
        edits = {}
        for name, args, kwargs in self.env.telegram.calls:
            if name == "edit_message":
                assert kwargs["clear_buttons"]
                edits[args[:2]] = args[2]
        return edits


@pytest.fixture
async def desk(live_env: AppEnv, api: httpx2.AsyncClient) -> RequestDesk:
    await live_env.add_user(1, 2, 3, is_admin=True)
    await live_env.add_user(APPLICANT, score=100)
    live_env.app.state.admin_ids = {1, 2, 3}
    desk = RequestDesk(live_env, api)
    await desk.setup()
    return desk


@pytest.fixture(autouse=True)
def _enable_points_request(live_env: AppEnv) -> None:
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_POINTS_REQUEST] = "true"


async def test_cards_go_to_selected_admins(desk: RequestDesk):
    await desk.route("admin_dm_group", 2, 3)
    result = await desk.submit()
    assert result.success, result.message
    assert sorted(desk.cards()) == [2, 3]
    assert await desk.score() == 90

    desk.env.telegram.calls.clear()
    await desk.call("cancel_request", 1, APPLICANT)
    await desk.route("admin_dm_group")
    await desk.submit()
    assert sorted(desk.cards()) == [1, 2, 3], "未指定接收人时发给全部管理员"


@pytest.mark.parametrize(
    ("action", "status", "text"),
    [("approve", "approved", "admin3"), ("deny", "rejected", "admin3")],
)
async def test_every_card_shows_the_decision(
    desk: RequestDesk, action: str, status: str, text: str
):
    await desk.route("admin_dm_group", 2, 3)
    await desk.submit()
    cards = desk.cards()
    event = await desk.press(action, 3)
    event.edit.assert_not_awaited()

    edits = desk.edits()
    assert edits.keys() == cards.items()
    assert all(text in content for content in edits.values())
    assert (await desk.request()).status == status
    assert await desk.score() == (90 if action == "approve" else 100)
    assert len(desk.added) == (1 if action == "approve" else 0)


async def test_cancel_expire_and_failure_update_every_card(desk: RequestDesk):
    await desk.route("admin_dm_group", 1, 2)
    await desk.submit()
    cards = desk.cards()
    desk.radarr_down = True
    await desk.press("approve", 1)
    assert desk.edits().keys() == cards.items()
    assert (await desk.request()).status == "failed"
    assert await desk.score() == 100

    for request_id, method in ((2, "cancel"), (3, "expire")):
        desk.env.telegram.calls.clear()
        await desk.submit()
        cards = desk.cards()
        if method == "cancel":
            await desk.call("cancel_request", request_id, APPLICANT)
        else:
            async with async_session() as session:
                await session.execute(
                    update(MediaRequest).values(expires_at=MediaRequest.created_at)
                )
                await session.commit()
            assert await desk.call("expire_pending_requests") == 1
        assert desk.edits().keys() == cards.items(), method


async def test_completion_updates_every_card(desk: RequestDesk):
    await desk.route("admin_dm_group", 1, 2)
    await desk.submit()
    cards = desk.cards()
    await desk.press("approve", 1)
    async with async_session() as session:
        [request] = await RequestRepository(session).claim_approved_for_completion(
            media_server_id=desk.media_id, exact_matches=[("tmdb", 5)]
        )
        approved = desk.edits()
        await sync_request_topic_card_status(
            NotificationService(desk.env.app),
            request,
            session=session,
            stage="completed",
            server_name="media",
            media_title="Dune",
            economy=EffectiveEconomyContext(),
        )
    completed = desk.edits()
    assert completed.keys() == cards.items()
    assert all(completed[card] != approved[card] for card in completed)


async def test_cards_stay_where_they_were_sent(desk: RequestDesk):
    """改动通知路由后，仍然更新原来会话中的卡片。"""
    await desk.route("chat_or_channel", target_chat_id=GROUP)
    await desk.submit()
    cards = desk.cards()
    assert list(cards) == [GROUP]
    await desk.route("chat_or_channel", target_chat_id=OTHER_GROUP)
    await desk.press("deny", 1)
    assert desk.edits().keys() == cards.items()


async def test_disabled_route_still_updates_cards(desk: RequestDesk):
    await desk.route("admin_dm_group", 2)
    await desk.submit()
    cards = desk.cards()
    await desk.route("disabled")
    await desk.press("deny", 2)
    assert desk.edits().keys() == cards.items()
    assert not (await desk.submit()).success


async def test_unreachable_admin_does_not_block_others(desk: RequestDesk):
    await desk.route("admin_dm_group", 1, 2)
    desk.env.telegram.unreachable = {1}
    assert (await desk.submit()).success
    cards = desk.cards()
    assert list(cards) == [2]
    await desk.press("deny", 2)
    assert desk.edits().keys() == cards.items()

    desk.env.telegram.unreachable = {1, 2}
    result = await desk.submit()
    assert not result.success
    assert await desk.score() == 100, "没有任何卡片送达时退回积分"


async def test_only_one_admin_can_decide(desk: RequestDesk):
    await desk.route("admin_dm_group")
    await desk.submit()
    await asyncio.gather(
        desk.press("approve", 1), desk.press("approve", 2), desk.press("deny", 3)
    )
    request = await desk.request()
    assert request.status in ("approved", "rejected")
    assert len(desk.added) == (1 if request.status == "approved" else 0)
    assert await desk.score() == (90 if request.status == "approved" else 100)
    assert len(desk.edits()) == 3
    assert all(
        str(request.approver_name) in content for content in desk.edits().values()
    )


async def test_former_admin_cannot_decide(desk: RequestDesk):
    await desk.route("admin_dm_group", 2)
    await desk.submit()
    desk.env.app.state.admin_ids = {1, 3}
    event = MagicMock(spec=events.CallbackQuery.Event, sender_id=2)
    event.answer = AsyncMock()
    await request_approve_by_id_handler(desk.env.app, event)
    event.answer.assert_awaited_once()
    assert (await desk.request()).status == "pending"


async def test_decision_before_other_cards_arrive(
    desk: RequestDesk, monkeypatch: pytest.MonkeyPatch
):
    """首位管理员在其余卡片送达前就处理完，后送达的卡片也要显示结果。"""
    await desk.route("admin_dm_group", 1, 2)
    original = NotificationService.emit_sync

    async def decide_first(self: NotificationService, *args: Any, **kwargs: Any) -> Any:
        sent = await original(self, *args, **kwargs)
        await desk.press("deny", 1)
        return sent

    monkeypatch.setattr(NotificationService, "emit_sync", decide_first)
    await desk.submit()
    assert desk.edits().keys() == desk.cards().items()


async def _forget_cards(message_id: int) -> None:
    """把记录改成升级前的样子：只有消息 ID。"""
    async with async_session() as session:
        await session.execute(
            update(MediaRequest).values(
                review_cards_json=None, topic_message_id=message_id
            )
        )
        await session.commit()


async def test_requests_from_before_the_upgrade(desk: RequestDesk):
    await desk.route("chat_or_channel", target_chat_id=GROUP)
    await desk.submit()
    await _forget_cards(500)
    await desk.press("deny", 1)
    assert list(desk.edits()) == [(GROUP, 500)]


async def test_old_message_id_is_never_used_in_private_chats(desk: RequestDesk):
    """旧卡片在群里；路由改为私聊后不能误改私聊中编号相同的消息。"""
    await desk.route("chat_or_channel", target_chat_id=GROUP)
    await desk.submit()
    await _forget_cards(500)
    await desk.route("admin_dm_group", 2)
    await desk.press("deny", 1)
    assert desk.edits() == {}
    assert (await desk.request()).status == "rejected"

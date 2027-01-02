"""求片审核：卡片投递到路由的全部目标，处理后逐张更新。"""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from sqlalchemy import func, select, update
from telethon import events

from bot.media import request_approve_by_id_handler, request_deny_handler
from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from core.database import async_session
from core.time_utils import utc_now
from models.orm import LibraryBinding, MediaRequest, TelegramUser
from repositories.config_repo import ConfigRepository
from repositories.request_repo import RequestRepository
from services import request_service
from services.notification_renderer import EffectiveEconomyContext
from services.notification_service import NotificationService
from services.request_service import RequestService, sync_request_topic_card_status
from services.server_service import ServerService
from services.user_service import UserService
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
        self.media_id, _ = await self.env.add_media_server(
            "emby", name="media", allow_request=True, request_points_mode="fixed"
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

    def edits(self, *, pending: bool = False) -> dict[tuple[int, int], str]:
        """每张卡片最后一次更新的内容：默认为显示结果并移除按钮的更新。

        ``pending`` 为真时返回仍待审核、保留按钮的更新。
        """
        edits = {}
        for name, args, kwargs in self.env.telegram.calls:
            if name == "edit_message" and kwargs["clear_buttons"] is not pending:
                assert bool(kwargs["buttons"]) is pending
                edits[args[:2]] = args[2]
        return edits

    async def wait_for_refresh(self) -> None:
        """等待想看人数的后台更新完成。"""
        await asyncio.sleep(0.05)
        await self.env.settle()

    async def follow(self, user_id: int, request_id: int = 1) -> httpx2.Response:
        url = f"/api/miniapp/tools/{self.media_id}/request/{request_id}/follow"
        return await self.http.post(url, headers=login(user_id))

    async def unfollow(self, user_id: int, request_id: int = 1) -> httpx2.Response:
        url = f"/api/miniapp/tools/requests/{request_id}/follow"
        return await self.http.delete(url, headers=login(user_id))

    async def list_requests(self, user_id: int) -> list[dict[str, Any]]:
        url = "/api/miniapp/tools/requests"
        response = await self.http.get(url, headers=login(user_id))
        assert response.status_code == 200, response.text
        return response.json()["items"]

    async def arrive(self) -> None:
        """媒体服务器通知影片已入库。"""
        response = await self.http.post(
            "/webhook/emby",
            params={"token": "media-token"},
            json={
                "Title": "New movie",
                "Date": "2026-12-01T00:00:00Z",
                "Event": "library.new",
                "Severity": "Info",
                "Server": {"Name": "media", "Id": "s", "Version": "4.9"},
                "Item": {
                    "Id": "77",
                    "ServerId": "s",
                    "Name": "Dune",
                    "Type": "Movie",
                    "ProviderIds": {"Tmdb": "5"},
                },
            },
        )
        assert response.status_code < 300, response.text
        await self.env.settle()

    async def private_messages(self) -> dict[int, list[str]]:
        """按收件人汇总 Bot 发出的私聊，不含管理员的审核卡片。"""
        await NotificationService(self.env.app).runtime.drain(10)
        messages: dict[int, list[str]] = {}
        for name, args, kwargs in self.env.telegram.calls:
            if name == "send_message" and not kwargs.get("buttons"):
                text = str(args or kwargs)
                messages.setdefault(kwargs["chat_id"], []).append(text)
        return messages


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


FAN, OTHER_FAN = 20, 21


@pytest.fixture
async def fans(desk: RequestDesk, monkeypatch: pytest.MonkeyPatch) -> RequestDesk:
    """两名在同一服务器有账号的成员，可以登记想看。"""
    monkeypatch.setattr(request_service, "CARD_REFRESH_DELAY_SECONDS", 0)
    for user_id in (APPLICANT, FAN, OTHER_FAN):
        await desk.env.add_account(user_id, desk.media_id, f"m{user_id}")
    await desk.route("admin_dm_group", 2, 3)
    assert (await desk.submit()).success
    return desk


async def test_followers_are_counted_on_cards(fans: RequestDesk):
    cards = fans.cards()
    responses = await asyncio.gather(
        fans.follow(FAN), fans.follow(OTHER_FAN), fans.follow(FAN)
    )
    assert [r.status_code for r in responses] == [200] * 3
    await fans.wait_for_refresh()
    edits = fans.edits(pending=True)
    assert edits.keys() == cards.items()
    assert all("<b>3</b> 人" in content for content in edits.values())
    assert await fans.score() == 90, "登记想看不影响申请人的积分"

    assert (await fans.unfollow(FAN)).status_code == 200
    await fans.wait_for_refresh()
    assert all("<b>2</b> 人" in c for c in fans.edits(pending=True).values())
    assert (await fans.unfollow(FAN)).status_code == 400

    await fans.press("deny", 2)
    assert fans.edits().keys() == cards.items()


async def test_follower_sees_request_without_private_details(fans: RequestDesk):
    await fans.follow(FAN)
    [followed] = await fans.list_requests(FAN)
    assert followed["is_follower"]
    assert followed["wanted_count"] == 2
    assert followed["reserved_cost"] == 0
    assert f"user{APPLICANT}" not in json.dumps(followed)
    assert "user_id" not in followed
    [own] = await fans.list_requests(APPLICANT)
    assert not own["is_follower"]
    assert own["reserved_cost"] == 10
    assert await fans.list_requests(OTHER_FAN) == []


async def test_search_marks_open_requests(fans: RequestDesk):
    async def search(user_id: int) -> dict[str, Any]:
        response = await fans.http.get(
            f"/api/miniapp/tools/{fans.media_id}/request/search",
            params={"library": "Movies", "query": "dune"},
            headers=login(user_id),
        )
        [item] = response.json()
        return item["request"]

    await fans.follow(FAN)
    assert await search(FAN) == {
        "id": 1,
        "is_approved": False,
        "wanted_count": 2,
        "is_own": False,
        "is_following": True,
    }
    assert (await search(APPLICANT))["is_own"]
    assert not (await search(OTHER_FAN))["is_following"]
    await fans.press("deny", 2)
    assert await search(OTHER_FAN) is None


async def test_follow_is_refused_when_not_applicable(fans: RequestDesk):
    assert (await fans.follow(APPLICANT)).status_code == 400
    assert (await fans.follow(FAN, request_id=99)).status_code == 400
    outsider = 30
    await fans.env.add_user(outsider)
    assert (await fans.follow(outsider)).status_code in (403, 404)

    other_server = await fans.env.add_server(name="other", allow_request=True)
    await fans.env.add_account(outsider, other_server, "m30")
    url = f"/api/miniapp/tools/{other_server}/request/1/follow"
    response = await fans.http.post(url, headers=login(outsider))
    assert response.status_code == 400, "不能登记其他服务器上的求片"

    await fans.press("deny", 2)
    assert (await fans.follow(FAN)).status_code == 400


async def test_everyone_is_told_when_the_movie_arrives(fans: RequestDesk):
    await fans.follow(FAN)
    await fans.press("approve", 2)
    assert FAN not in await fans.private_messages(), "批准时只通知申请人"
    assert (await fans.follow(OTHER_FAN)).status_code == 200, "批准后仍可登记"

    fans.env.telegram.calls.clear()
    await fans.arrive()
    messages = await fans.private_messages()
    assert messages.keys() == {APPLICANT, FAN, OTHER_FAN}
    assert "求片影片已入库" in messages[APPLICANT][0]
    assert "想看的影片已入库" in messages[FAN][0]
    assert (await fans.list_requests(FAN))[0]["completed_at"]
    assert (await fans.follow(OTHER_FAN)).status_code == 400

    fans.env.telegram.calls.clear()
    await fans.arrive()
    assert await fans.private_messages() == {}, "重复的入库通知不再打扰"


@pytest.mark.parametrize("ending", ["deny", "cancel", "expire", "failure"])
async def test_followers_are_told_when_request_closes(fans: RequestDesk, ending: str):
    await fans.follow(FAN)
    await fans.wait_for_refresh()
    fans.env.telegram.calls.clear()
    if ending == "deny":
        await fans.press("deny", 2)
    elif ending == "cancel":
        await fans.call("cancel_request", 1, APPLICANT)
    elif ending == "failure":
        fans.radarr_down = True
        await fans.press("approve", 2)
    else:
        async with async_session() as session:
            await session.execute(
                update(MediaRequest).values(expires_at=MediaRequest.created_at)
            )
            await session.commit()
        await fans.call("expire_pending_requests")
    [message] = (await fans.private_messages())[FAN]
    assert "想看的影片暂不会入库" in message
    assert f"user{APPLICANT}" not in message


async def test_refresh_does_not_reopen_a_decided_card(
    fans: RequestDesk, monkeypatch: pytest.MonkeyPatch
):
    """更新人数期间管理员刚好处理完，卡片最终要显示处理结果。"""
    original = NotificationService.edit_messages
    decided = False

    async def decide_first(self: NotificationService, *args: Any, **kw: Any) -> None:
        nonlocal decided
        if kw.get("buttons") and not decided:
            decided = True
            await fans.press("deny", 2)
        await original(self, *args, **kw)

    monkeypatch.setattr(NotificationService, "edit_messages", decide_first)
    await fans.follow(FAN)
    await fans.wait_for_refresh()
    assert decided
    last_edit = {
        args[:2]: kwargs["clear_buttons"]
        for name, args, kwargs in fans.env.telegram.calls
        if name == "edit_message"
    }
    assert last_edit.keys() == fans.cards().items()
    assert all(last_edit.values())


async def test_arr_errors_do_not_expose_the_server(fans: RequestDesk):
    """失败原因会发给申请人、跟随者和审核群，不能带有 Arr 的地址。"""
    client = fans.env.app.state.radarr_clients[fans.arr_id]
    client._client = httpx2.AsyncClient(
        base_url="http://admin:s3cret@192.168.1.5:7878/radarr",
        transport=httpx2.MockTransport(fans._radarr),
    )
    await fans.follow(FAN)
    fans.radarr_down = True
    await fans.press("approve", 2)
    [followed] = await fans.list_requests(FAN)
    assert followed["fail_reason"] == "添加失败：下载服务返回错误 400"
    await fans.private_messages()
    seen = json.dumps(followed) + str(fans.env.telegram.calls)
    assert "下载服务返回错误 400" in str(fans.env.telegram.calls)
    assert "s3cret" not in seen
    assert "192.168.1.5" not in seen


async def test_unchanged_count_does_not_edit_cards(
    fans: RequestDesk, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(request_service, "CARD_REFRESH_DELAY_SECONDS", 0.1)
    fans.env.telegram.calls.clear()
    await fans.follow(FAN)
    await fans.wait_for_refresh()
    edits = len(fans.env.telegram.calls)
    assert edits == 2, "两张审核卡片各更新一次"
    await fans.follow(FAN)
    await asyncio.gather(fans.unfollow(FAN), fans.follow(OTHER_FAN))
    await fans.wait_for_refresh()
    assert len(fans.env.telegram.calls) == edits, "人数没有变化"


async def test_cancelling_repeatedly_is_limited(desk: RequestDesk):
    """撤销会全额退款，反复提交和撤销不能不断给审核人发卡片。"""
    await desk.route("admin_dm_group", 2)
    results = []
    for request_id in range(1, 8):
        results.append((await desk.submit()).success)
        await desk.call("cancel_request", request_id, APPLICANT)
    assert results == [True] * 5 + [False] * 2
    assert await desk.score() == 100
    async with async_session() as session:
        await session.execute(
            update(MediaRequest).values(resolved_at=utc_now() - timedelta(hours=1))
        )
        await session.commit()
    assert (await desk.submit()).success


async def leave(desk: RequestDesk, user_id: int) -> None:
    async with async_session() as session:
        result = await UserService(desk.env.app, session).delete_account(
            user_id, "both"
        )
        assert result.success, result.message


async def test_followers_keep_the_request_when_applicant_leaves(fans: RequestDesk):
    await fans.follow(FAN)
    await fans.follow(OTHER_FAN)
    await leave(fans, APPLICANT)
    [taken_over] = await fans.list_requests(FAN)
    assert not taken_over["is_follower"]
    assert (taken_over["wanted_count"], taken_over["reserved_cost"]) == (2, 0)
    [followed] = await fans.list_requests(OTHER_FAN)
    assert followed["is_follower"]

    fans.env.telegram.calls.clear()
    await fans.press("approve", 2)
    await fans.arrive()
    messages = await fans.private_messages()
    assert messages.keys() == {FAN, OTHER_FAN}


async def test_new_owner_is_not_refunded(fans: RequestDesk):
    """预留的积分属于已离开的申请人，不能退给接手的跟随者。"""
    await fans.follow(FAN)
    async with async_session() as session:
        before = (await session.get_one(TelegramUser, FAN)).score
    await leave(fans, APPLICANT)
    await fans.press("deny", 2)
    async with async_session() as session:
        assert (await session.get_one(TelegramUser, FAN)).score == before


async def test_request_without_followers_leaves_with_applicant(fans: RequestDesk):
    """旧卡片上的按钮必须移除：SQLite 会把编号分配给之后的求片。"""
    cards = fans.cards()
    await leave(fans, APPLICANT)
    async with async_session() as session:
        assert await RequestRepository(session).get_by_id(1) is None
    assert fans.edits().keys() == cards.items()
    assert all("申请人已离开" in content for content in fans.edits().values())


async def test_leaving_survives_a_decision_made_meanwhile(
    desk: RequestDesk, monkeypatch: pytest.MonkeyPatch
):
    """撤销第一条求片时，其他管理员恰好处理了第二条，成员仍要能完整删除。"""
    async with async_session() as session:
        repo = RequestRepository(session)
        for media_id in (11, 12, 13):
            created = await repo.create_request(
                user_id=APPLICANT,
                media_server_id=desk.media_id,
                arr_id=desk.arr_id,
                library_name="Movies",
                media_type="tmdb",
                media_id=media_id,
                title="Dune",
                reserved_cost=0,
            )
            assert created is not None
    original = RequestService._sync_topic_card_status
    pending = [2]

    async def sync(self: RequestService, *args: Any, **kwargs: Any) -> None:
        await original(self, *args, **kwargs)
        if pending:
            await desk.call("handle_rejection", pending.pop(), "admin")

    monkeypatch.setattr(RequestService, "_sync_topic_card_status", sync)
    async with async_session() as session:
        result = await UserService(desk.env.app, session).delete_account(
            APPLICANT, "both", emit_notification=True
        )
    assert result.success, result.message
    async with async_session() as session:
        assert await session.get(TelegramUser, APPLICANT) is None


@pytest.mark.parametrize("decision", ["reject", "cancel"])
async def test_decision_while_cards_fail_to_send(
    fans: RequestDesk, monkeypatch: pytest.MonkeyPatch, decision: str
):
    """求片提交后即可在小程序中处理，此时卡片发送失败不应报错或重复通知。"""
    await fans.call("cancel_request", 1, APPLICANT)

    async def fail(*_args: Any, **_kwargs: Any) -> list[tuple[int, int]]:
        await fans.follow(FAN, 2)
        if decision == "reject":
            await fans.call("handle_rejection", 2, "admin")
        else:
            await fans.call("cancel_request", 2, APPLICANT)
        return []

    monkeypatch.setattr(NotificationService, "emit_sync", fail)
    fans.env.telegram.calls.clear()
    result = await fans.submit()
    assert "已被处理" in result.message
    messages = await fans.private_messages()
    assert len(messages[FAN]) == 1
    assert await fans.score() == 100


async def test_cards_name_the_new_owner(fans: RequestDesk):
    await fans.follow(FAN)
    await fans.wait_for_refresh()
    await leave(fans, APPLICANT)
    edits = fans.edits(pending=True)
    assert edits.keys() == fans.cards().items()
    assert all(f"id={FAN}" in content for content in edits.values())


@pytest.mark.parametrize("radarr_down", [False, True])
async def test_applicant_leaves_during_approval(
    fans: RequestDesk, monkeypatch: pytest.MonkeyPatch, radarr_down: bool
):
    fans.radarr_down = radarr_down
    original = RequestService._lookup_arr_item

    async def lookup(*args: Any) -> Any:
        await leave(fans, APPLICANT)
        return await original(*args)

    monkeypatch.setattr(RequestService, "_lookup_arr_item", staticmethod(lookup))
    event = await fans.press("approve", 2)
    event.edit.assert_awaited()


async def search_movie(desk: RequestDesk, user_id: int, **movie: Any) -> dict[str, Any]:
    """以指定的 Radarr 状态搜索影片。"""
    client = desk.env.app.state.radarr_clients[desk.arr_id]
    client._client = httpx2.AsyncClient(
        base_url="http://radarr.test",
        transport=httpx2.MockTransport(
            lambda _: httpx2.Response(200, json=[MOVIE | movie])
        ),
    )
    response = await desk.http.get(
        f"/api/miniapp/tools/{desk.media_id}/request/search",
        params={"library": "Movies", "query": "dune"},
        headers=login(user_id),
    )
    [item] = response.json()
    return item


async def test_search_after_approval(fans: RequestDesk):
    await fans.press("approve", 2)
    waiting = await search_movie(fans, FAN, id=77)
    assert waiting["status"] == "existing"
    assert waiting["request"]["is_approved"], "等待入库期间可以登记想看"
    arrived = await search_movie(fans, FAN, id=77, hasFile=True)
    assert (arrived["status"], arrived["request"]) == ("existing", None)
    removed = await search_movie(fans, FAN)
    assert (removed["status"], removed["request"]) == ("new", None), "可以重新求片"


async def test_follower_is_told_when_cards_cannot_be_sent(
    desk: RequestDesk, monkeypatch: pytest.MonkeyPatch
):
    """求片在卡片送达前就可见，此时登记的成员也要收到结果。"""
    await desk.env.add_account(FAN, desk.media_id, "m20")
    await desk.route("admin_dm_group", 2)

    async def follow_then_fail(*_args: Any, **_kwargs: Any) -> list[Any]:
        await desk.follow(FAN)
        return []

    monkeypatch.setattr(NotificationService, "emit_sync", follow_then_fail)
    assert not (await desk.submit()).success
    assert "暂不会入库" in (await desk.private_messages())[FAN][0]


async def test_following_many_requests(fans: RequestDesk):
    """登记过很多影片时，较早的求片仍显示为已登记。"""
    await fans.follow(FAN)
    async with async_session() as session:
        repo = RequestRepository(session)
        for media_id in range(100, 160):
            created = await repo.create_request(
                user_id=APPLICANT,
                media_server_id=fans.media_id,
                arr_id=fans.arr_id,
                library_name="Movies",
                media_type="tmdb",
                media_id=media_id,
                title="x",
                reserved_cost=0,
            )
            assert created is not None
            await repo.add_follower(created.id, FAN)
    assert (await search_movie(fans, FAN))["request"]["is_following"]


@pytest.mark.parametrize("which", ["arr_id", "media_id"])
@pytest.mark.parametrize("status", ["pending", "processing"])
async def test_deleting_a_server_returns_reserved_points(
    desk: RequestDesk, which: str, status: str
):
    """求片记录会随服务器一并删除，要先退回积分并告诉申请人。"""
    await desk.route("admin_dm_group", 1, 2)
    before = await desk.score()
    assert (await desk.submit(10)).success
    assert await desk.score() == before - 10
    async with async_session() as session:
        await session.execute(update(MediaRequest).values(status=status))
        await session.commit()
        service = ServerService(desk.env.app, session)
        assert (await service.delete_server(getattr(desk, which))).success
        assert await session.scalar(select(func.count(MediaRequest.id))) == 0
    assert await desk.score() == before
    assert len(desk.edits()) == 2, "审核卡片应移除按钮并写明结果"
    assert all("已被移除" in text for text in desk.edits().values())
    [note] = (await desk.private_messages())[APPLICANT]
    assert "已被移除" in note


async def test_submit_while_the_download_service_is_offline(desk: RequestDesk):
    await desk.route("admin_dm_group", 1, 2)
    before = await desk.score()

    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused http://10.0.0.2", request=request)

    client = desk.env.app.state.radarr_clients[desk.arr_id]
    client._client = httpx2.AsyncClient(
        base_url="http://radarr.test", transport=httpx2.MockTransport(refuse)
    )
    result = await desk.submit(10)
    assert result.message == "暂时无法连接下载服务，请稍后再试。"
    assert await desk.score() == before


async def test_rebound_library_does_not_add_another_movie(desk: RequestDesk):
    """媒体库改绑 Sonarr 后，同一编号是另一部影片，旧求片不能照旧批准。"""
    await desk.route("admin_dm_group", 1, 2)
    before = await desk.score()
    assert (await desk.submit(10)).success
    sonarr_id = await desk.env.add_server(name="sonarr", server_type="sonarr")
    contacted: list[str] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        contacted.append(request.method)
        return httpx2.Response(200, json=[{"title": "无关的剧集", "tvdbId": 5}])

    desk.env.app.state.sonarr_clients[sonarr_id] = SonarrClient(
        httpx2.AsyncClient(
            base_url="http://sonarr.test", transport=httpx2.MockTransport(handle)
        ),
        "key",
    )
    async with async_session() as session:
        await session.execute(update(LibraryBinding).values(arr_id=sonarr_id))
        await session.commit()
    await desk.press("approve", 1)
    request = await desk.request()
    assert contacted == []
    assert request.status == "failed"
    assert "已改用其他下载服务" in (request.fail_reason or "")
    assert await desk.score() == before


async def test_request_interrupted_by_a_restart_is_refunded(desk: RequestDesk):
    """审批途中重启：启动时关闭这条求片并退回积分，重复执行不会多退。"""
    await desk.route("admin_dm_group", 1, 2)
    before = await desk.score()
    assert (await desk.submit()).success
    assert await desk.score() == before - 10
    async with async_session() as session:
        await session.execute(update(MediaRequest).values(status="processing"))
        await session.commit()
    assert await desk.call("release_interrupted_requests") == 1
    assert await desk.call("release_interrupted_requests") == 0
    request = await desk.request()
    assert (request.status, request.cost_status) == ("failed", "released")
    assert request.fail_reason == "BOT服务重启导致审批中断，请重新提交求片"
    assert await desk.score() == before

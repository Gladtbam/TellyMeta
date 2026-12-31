"""片源报错、服务状态与公告、登录设备、运营概览。"""

import asyncio
import contextlib
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from telethon import events

from bot.media import media_issue_handler
from clients import media_server_client
from core.database import async_session
from core.time_utils import utc_now
from models.orm import MediaRequest, ServerInstance, TelegramUser
from repositories.request_repo import RequestRepository
from services import server_status_service
from services.media_issue_service import MAX_OPEN_ISSUES_PER_USER
from services.notification_service import NotificationService
from tests.support import MEDIA_KINDS, AppEnv, FakeMediaServer, login, wait_until

ADMIN, OTHER_ADMIN, ME, OTHER = 1, 2, 9, 10


class Community:
    """一台媒体服务器、两名管理员与两名成员。"""

    def __init__(self, env: AppEnv, http: httpx2.AsyncClient) -> None:
        self.env = env
        self.http = http
        self.server_id = 0
        self.media = FakeMediaServer("emby")
        self.media_ids: dict[int, str] = {}

    async def setup(self, kind: str = "emby") -> None:
        self.server_id, self.media = await self.env.add_media_server(kind, name="影院")
        for user_id in (ME, OTHER):
            self.media_ids[user_id] = self.media.add_user(f"u{user_id}")
            await self.env.add_account(user_id, self.server_id, self.media_ids[user_id])

    async def call(self, method: str, path: str, user_id: int = ME, **kw: Any) -> Any:
        return await self.http.request(
            method, f"/api/miniapp{path}", headers=login(user_id), **kw
        )

    async def get(self, path: str, user_id: int = ME, **params: Any) -> Any:
        response = await self.call("GET", path, user_id, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    async def report(self, user_id: int = ME, **fields: Any) -> httpx2.Response:
        body = {"server_id": self.server_id, "kind": "subtitle", "title": "Dune"}
        return await self.call("POST", "/issues", user_id, json=body | fields)

    async def press(self, action: str, admin_id: int, issue_id: int = 1) -> Any:
        event = MagicMock(spec=events.CallbackQuery.Event, sender_id=admin_id)
        event.pattern_match = MagicMock()
        event.pattern_match.groups.return_value = (
            action.encode(),
            str(issue_id).encode(),
        )
        event.answer = AsyncMock()
        await media_issue_handler(self.env.app, event)
        return event

    def cards(self) -> dict[int, tuple[int, str]]:
        """带处理按钮的卡片：会话 ID -> (消息 ID, 内容)。"""
        return {
            kwargs["chat_id"]: (number, str(kwargs) + str(args))
            for number, (name, args, kwargs) in enumerate(self.env.telegram.calls, 1)
            if name == "send_message" and kwargs.get("buttons")
        }

    def edits(self) -> dict[tuple[int, int], str]:
        return {
            args[:2]: args[2]
            for name, args, kwargs in self.env.telegram.calls
            if name == "edit_message" and kwargs["clear_buttons"]
        }

    async def sent_to(self, chat_id: int) -> list[str]:
        """返回发往某会话、不带按钮的消息。"""
        await NotificationService(self.env.app).runtime.drain(10)
        return [
            str(kwargs) + str(args)
            for name, args, kwargs in self.env.telegram.calls
            if name == "send_message"
            and kwargs["chat_id"] == chat_id
            and not kwargs.get("buttons")
        ]


@pytest.fixture
async def town(live_env: AppEnv, api: httpx2.AsyncClient) -> Community:
    await live_env.add_user(ADMIN, OTHER_ADMIN, is_admin=True)
    live_env.app.state.admin_ids = {ADMIN, OTHER_ADMIN}
    town = Community(live_env, api)
    await town.setup()
    return town


# ---------- 片源报错 ----------


async def test_issue_is_sent_handled_and_answered(town: Community):
    response = await town.report(title=" <b>Dune</b> ", detail="第 12 分钟\n没有字幕")
    assert response.status_code == 200, response.text
    cards = town.cards()
    assert cards.keys() == {ADMIN, OTHER_ADMIN}, "默认私聊全部管理员"
    text = cards[ADMIN][1]
    assert "&lt;b&gt;Dune&lt;/b&gt;" in text
    assert "字幕缺失或错误" in text
    assert "没有字幕" in text

    [issue] = await town.get("/admin/issues", ADMIN)
    assert issue["title"] == "<b>Dune</b>"
    assert (issue["user_id"], issue["user_name"]) == (ME, f"user{ME}")
    response = await town.call(
        "POST",
        f"/admin/issues/{issue['id']}",
        ADMIN,
        json={"status": "resolved", "reply": "已换字幕"},
    )
    assert response.status_code == 200, response.text
    assert town.edits().keys() == {(chat, card[0]) for chat, card in cards.items()}
    assert all("已换字幕" in content for content in town.edits().values())
    [message] = await town.sent_to(ME)
    assert "已换字幕" in message

    assert await town.get("/admin/issues", ADMIN) == []
    [handled] = await town.get("/admin/issues", ADMIN, is_open=False)
    assert handled["handler_name"] == f"user{ADMIN}"
    [mine] = await town.get("/issues")
    assert (mine["status"], mine["reply"]) == ("resolved", "已换字幕")
    assert "handler_name" not in mine
    assert await town.get("/issues", OTHER) == []


async def test_issue_is_handled_once(town: Community):
    await town.report()
    presses = await asyncio.gather(
        town.press("ok", ADMIN), town.press("no", OTHER_ADMIN), town.press("ok", ADMIN)
    )
    alerts = [event.answer.await_args.kwargs["alert"] for event in presses]
    assert sorted(alerts) == [False, True, True]
    assert len(await town.sent_to(ME)) == 1
    [issue] = await town.get("/admin/issues", ADMIN, is_open=False)
    assert all(issue["handler_name"] in content for content in town.edits().values())


async def test_issue_handled_before_all_cards_arrive(
    town: Community, monkeypatch: pytest.MonkeyPatch
):
    send = NotificationService.emit_sync

    async def handle_first(self: Any, *args: Any, **kwargs: Any) -> Any:
        cards = await send(self, *args, **kwargs)
        await town.press("ok", ADMIN)
        return cards

    monkeypatch.setattr(NotificationService, "emit_sync", handle_first)
    await town.report()
    assert {chat for chat, _ in town.edits()} == {ADMIN, OTHER_ADMIN}


async def test_former_admin_cannot_handle_issue(town: Community):
    await town.report()
    town.env.app.state.admin_ids = {ADMIN}
    await town.press("ok", OTHER_ADMIN)
    assert len(await town.get("/admin/issues", ADMIN)) == 1


async def test_issue_limits(town: Community):
    assert (await town.report(server_id=99)).status_code in (403, 404)
    assert (await town.report(title="  ")).status_code == 422
    assert (await town.report(detail="x" * 501)).status_code == 422
    assert (await town.report(kind="unknown")).status_code == 422
    for _ in range(MAX_OPEN_ISSUES_PER_USER):
        assert (await town.report()).status_code == 200
    assert (await town.report()).status_code == 400
    assert (await town.report(OTHER)).status_code == 200, "上限按人计算"
    await town.press("no", ADMIN)
    assert (await town.report()).status_code == 200
    missing = await town.call(
        "POST", "/admin/issues/99", ADMIN, json={"status": "resolved"}
    )
    assert missing.status_code == 400


async def test_issue_limit_holds_for_parallel_requests(town: Community):
    responses = await asyncio.gather(*(town.report() for _ in range(12)))
    accepted = [r for r in responses if r.status_code == 200]
    assert len(accepted) == MAX_OPEN_ISSUES_PER_USER
    assert len(await town.get("/admin/issues", ADMIN)) == MAX_OPEN_ISSUES_PER_USER


async def test_issue_is_kept_when_cards_cannot_be_sent(town: Community):
    town.env.telegram.unreachable = {ADMIN, OTHER_ADMIN}
    assert (await town.report()).status_code == 200
    assert len(await town.get("/admin/issues", ADMIN)) == 1
    town.env.telegram.unreachable = set()
    await town.press("ok", ADMIN)
    assert len(await town.sent_to(ME)) == 1


async def test_old_card_does_not_reach_newer_issue(town: Community):
    """提交人离开后报错随之删除，编号不能分配给之后的报错。"""
    await town.report()
    async with async_session() as session:
        await session.delete(await session.get(TelegramUser, ME))
        await session.commit()
    await town.report(OTHER)
    await town.press("no", ADMIN, issue_id=1)
    [issue] = await town.get("/admin/issues", ADMIN)
    assert (issue["user_id"], issue["id"]) == (OTHER, 2)


async def test_issues_disappear_with_their_server(town: Community):
    await town.report()
    async with async_session() as session:
        await session.delete(await session.get(ServerInstance, town.server_id))
        await session.commit()
    assert await town.get("/issues") == []
    assert await town.get("/admin/issues", ADMIN) == []


# ---------- 服务状态与公告 ----------


async def test_member_sees_status_of_own_servers(town: Community):
    second, second_media = await town.env.add_media_server("jellyfin", name="备用")
    await town.env.add_account(ME, second, second_media.add_user("me"))
    second_media.down = True
    status = await town.get("/service_status")
    assert status["announcement"] is None
    assert {s["name"]: s["is_online"] for s in status["servers"]} == {
        "影院": True,
        "备用": False,
    }
    [server] = (await town.get("/service_status", OTHER))["servers"]
    assert server["name"] == "影院", "看不到自己没有账号的服务器"


async def test_status_probe_is_shared(town: Community, monkeypatch: pytest.MonkeyPatch):
    town.media.delay = 0.05
    users = [ME, OTHER] * 5
    await asyncio.gather(*(town.get("/service_status", user) for user in users))
    await town.get("/service_status")
    assert town.media.probes == 1

    town.media.down = True
    assert (await town.get("/service_status"))["servers"][0]["is_online"]
    monkeypatch.setattr(server_status_service, "PROBE_TTL_SECONDS", -1)
    assert not (await town.get("/service_status"))["servers"][0]["is_online"]


async def test_slow_server_does_not_hold_up_others(
    town: Community, monkeypatch: pytest.MonkeyPatch
):
    """服务器一直不返回完整响应时，按时判定离线，且等待期间不占用数据库连接。"""

    is_probing = asyncio.Event()

    async def trickle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        await reader.readuntil(b"\r\n\r\n")
        is_probing.set()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 9999\r\n\r\n")
        with contextlib.suppress(ConnectionError):
            while True:
                writer.write(b" ")
                await writer.drain()
                await asyncio.sleep(0.05)

    # 留足时间让全部请求进入等待，慢的机器上也不会在查询途中就判定离线
    monkeypatch.setattr(media_server_client, "_PROBE_TIMEOUT_SECONDS", 2)
    server = await asyncio.start_server(trickle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = town.env.app.state.media_clients[town.server_id]
    client._client = httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}")
    pool = town.env.app.state.db_engine.pool
    waiting = [asyncio.create_task(town.get("/service_status")) for _ in range(8)]
    await is_probing.wait()
    await wait_until(lambda: pool.checkedout() == 0)
    assert not any(task.done() for task in waiting)  # 仍在等待服务器响应
    async with asyncio.timeout(10):
        results = await asyncio.gather(*waiting)
    assert not any(r["servers"][0]["is_online"] for r in results)
    server.close()


async def publish(town: Community, **fields: Any) -> httpx2.Response:
    body = {"text": "今晚 <升级>", "notify_group": True} | fields
    return await town.call("PUT", "/admin/announcement", ADMIN, json=body)


async def test_announcement_is_published_and_ended(town: Community):
    ends_at = utc_now() + timedelta(hours=1)
    response = await publish(town, ends_at=ends_at.isoformat())
    assert response.status_code == 200, response.text
    assert "已发送到群组" in response.json()["message"]
    [message] = await town.sent_to(-1001)
    assert "今晚 &lt;升级&gt;" in message
    shown = (await town.get("/service_status"))["announcement"]
    assert shown["text"] == "今晚 <升级>"

    ended = await town.call(
        "DELETE", "/admin/announcement", ADMIN, params={"notify_group": True}
    )
    assert ended.status_code == 200, ended.text
    assert (await town.get("/service_status"))["announcement"] is None
    assert len(await town.sent_to(-1001)) == 2
    again = await town.call("DELETE", "/admin/announcement", ADMIN)
    assert again.status_code == 400


async def test_announcement_expires_and_can_stay_silent(
    town: Community, monkeypatch: pytest.MonkeyPatch
):
    now = utc_now()
    past = await publish(town, ends_at=(now - timedelta(minutes=1)).isoformat())
    assert past.status_code == 400
    assert (await publish(town, text=" ")).status_code == 422
    assert (await publish(town, text="x" * 501)).status_code == 422

    await publish(
        town, ends_at=(now + timedelta(hours=1)).isoformat(), notify_group=False
    )
    assert await town.sent_to(-1001) == []
    assert (await town.get("/service_status"))["announcement"]
    monkeypatch.setattr(
        server_status_service, "utc_now", lambda: now + timedelta(hours=2)
    )
    assert (await town.get("/service_status"))["announcement"] is None


async def test_announcement_reports_unsent_group_message(town: Community):
    town.env.telegram.unreachable = {-1001}
    response = await publish(town)
    assert response.status_code == 200
    assert "没有发送到群组" in response.json()["message"]
    assert (await town.get("/service_status"))["announcement"]


# ---------- 登录设备 ----------


@pytest.fixture(params=MEDIA_KINDS)
async def cinema(
    request: pytest.FixtureRequest, live_env: AppEnv, api: httpx2.AsyncClient
) -> Community:
    cinema = Community(live_env, api)
    await cinema.setup(request.param)
    return cinema


async def test_devices_are_listed_and_signed_out(cinema: Community):
    media, server = cinema.media, cinema.server_id
    media.add_session(cinema.media_ids[ME], "tv", RemoteEndPoint="::ffff:192.0.2.7")
    playing = media.add_session(
        cinema.media_ids[ME],
        "phone",
        RemoteEndPoint="2001:db8::1",
        LastActivityDate="2026-11-01T00:00:00Z",
        NowPlayingItem={
            "Name": "Pilot",
            "SeriesName": "Show",
            "ParentIndexNumber": 1,
            "IndexNumber": 2,
        },
        PlayState={"IsPaused": True},
    )
    others = media.add_session(cinema.media_ids[OTHER], "laptop")

    devices = await cinema.get(f"/accounts/{server}/devices")
    assert [device["device_name"] for device in devices] == ["name-phone", "name-tv"]
    assert devices[0]["now_playing"] == "Show S01E02 Pilot"
    assert devices[0]["is_paused"]
    assert [device["ip"] for device in devices] == ["2001:db8::1", "192.0.2.7"]

    async def sign_out(session_id: str) -> int:
        path = f"/accounts/{server}/devices/{session_id}"
        return (await cinema.call("DELETE", path)).status_code

    assert await sign_out(others) == 404, "不能操作别人的设备"
    assert not media.writes
    assert await sign_out(playing) == 200
    assert media.writes[0] == ("POST", f"/Sessions/{playing}/Playing/Stop")
    assert [s["DeviceId"] for s in media.sessions] == ["tv", "laptop"]
    assert await sign_out(playing) == 404


async def test_device_errors(cinema: Community, monkeypatch: pytest.MonkeyPatch):
    path = f"/accounts/{cinema.server_id}/devices"
    session_id = cinema.media.add_session(cinema.media_ids[ME], "tv")
    original = cinema.media.handle

    async def refuse_delete(request: httpx2.Request) -> httpx2.Response:
        if request.method == "DELETE":
            return httpx2.Response(500)
        return await original(request)

    client = cinema.env.app.state.media_clients[cinema.server_id]
    monkeypatch.setattr(client._client._transport, "handler", refuse_delete)
    response = await cinema.call("DELETE", f"{path}/{session_id}")
    assert response.status_code == 502
    assert "重置密码" in response.json()["message"]

    cinema.media.down = True
    assert (await cinema.call("GET", path)).status_code == 503
    assert (await cinema.call("GET", path, 99)).status_code in (403, 404)


@pytest.mark.parametrize("body", ["<html>login</html>", '{"error": "x"}'])
async def test_unreadable_device_list(town: Community, body: str):
    """反向代理的错误页等异常内容，按服务器不可用处理。"""
    client = town.env.app.state.media_clients[town.server_id]
    client._client = httpx2.AsyncClient(
        base_url="http://media.test",
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, text=body)),
    )
    response = await town.call("GET", f"/accounts/{town.server_id}/devices")
    assert response.status_code == 503


async def test_ipv6_viewer_does_not_break_sessions(cinema: Community):
    """曾因按 IPv4 解析地址，一名 IPv6 观众就让全部会话读取失败。"""
    client = cinema.env.app.state.media_clients[cinema.server_id]
    movie = {"Id": uuid.uuid4().hex, "Name": "Dune", "Type": "Movie"}
    for device, ip in (("tv", "2001:db8::1"), ("phone", "192.0.2.1")):
        cinema.media.add_session(
            cinema.media_ids[ME], device, RemoteEndPoint=ip, NowPlayingItem=movie
        )
    assert len(await client.get_active_sessions()) == 2


# ---------- 运营概览 ----------


async def test_overview_counts_every_account_once(town: Community):
    now = utc_now()
    states: dict[int, dict[str, Any]] = {
        20: {"expires_at": now + timedelta(days=3), "auto_renew": True},
        21: {"expires_at": now + timedelta(days=30)},
        22: {"expires_at": now - timedelta(days=1), "is_banned": True},
        23: {"expires_at": now + timedelta(days=30), "is_traffic_suspended": True},
        24: {"expires_at": now + timedelta(days=2), "security_locked_at": now},
        25: {"expires_at": now - timedelta(days=9), "is_admin_bound": True},
        26: {"expires_at": now + timedelta(days=30), "is_admin_suspended": True},
    }
    for user_id, fields in states.items():
        await town.env.add_account(
            user_id, town.server_id, f"m{user_id}", cycle_traffic_bytes=100, **fields
        )
    async with async_session() as session:
        for media_id in (1, 2):
            session.add(
                MediaRequest(
                    user_id=ME,
                    media_server_id=town.server_id,
                    arr_id=town.server_id,
                    library_name="Movies",
                    media_type="tmdb",
                    media_id=media_id,
                    title=f"movie{media_id}",
                    status="pending" if media_id == 1 else "rejected",
                    expires_at=now + timedelta(days=1),
                )
            )
        await session.commit()
        await RequestRepository(session).add_follower(1, OTHER)
    await town.report()

    overview = await town.get("/admin/overview", ADMIN)
    assert overview["accounts"] == {
        "total": 9,
        "active": 5,
        "expired": 1,
        "traffic_suspended": 1,
        "security_locked": 1,
        "admin_suspended": 1,
    }
    # 成员 ME、OTHER 默认次日到期；安全锁定的账号同样会到期
    expiring = [account["user_id"] for account in overview["expiring"]]
    assert expiring == [ME, OTHER, 24, 20]
    assert overview["expiring_count"] == 4
    assert overview["expiring"][-1]["auto_renew"]
    [request] = overview["pending_requests"]
    assert (request["title"], request["wanted_count"]) == ("movie1", 2)
    assert (overview["pending_request_count"], overview["open_issue_count"]) == (1, 1)
    assert overview["servers"] == [
        {
            "id": town.server_id,
            "name": "影院",
            "server_type": "emby",
            "is_online": True,
            "account_count": 9,
            "cycle_traffic_bytes": 700,
        }
    ]

"""通知路由：管理员私聊的接收人选择与投递。"""

import inspect
import itertools
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from sqlalchemy import text

import bot.admin
from core.database import async_session
from core.time_utils import utc_now
from services.notification_renderer import DbBackupFailedPayload
from services.notification_service import NotificationService
from services.user_service import UserService
from tests.support import AppEnv, login

OPS = "ops_alert"
CHAT = -1009
_event_numbers = itertools.count()


class RouteApi:
    """以管理员 1 的身份读写通知路由，并触发一次运维告警观察接收人。"""

    def __init__(self, env: AppEnv, http: httpx2.AsyncClient) -> None:
        self.env = env
        self.http = http

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx2.Response:
        url = f"/api/settings{path}"
        return await self.http.request(method, url, headers=login(1), **kwargs)

    async def save(self, target: str, *, category: str = OPS, **fields: Any) -> Any:
        response = await self.try_save(target, category=category, **fields)
        assert response.status_code == 200, response.text
        return response.json()["route"]

    async def try_save(
        self, target: str, *, category: str = OPS, **fields: Any
    ) -> httpx2.Response:
        scope = "server" if fields.get("server_id") else "global"
        body = {"scope_type": scope, "category": category, "target_type": target}
        return await self.request("PUT", "/notification_routes", json=body | fields)

    async def load(self) -> Any:
        response = await self.request("GET", "/notification_routes")
        assert response.status_code == 200, response.text
        return response.json()

    async def selected(self, category: str = OPS) -> list[int]:
        routes = (await self.load())["global_routes"]
        return next(r["admin_ids"] for r in routes if r["category"] == category)

    async def alert(self, server_id: int | None = None) -> list[int]:
        """发出一条告警，返回收到消息的会话。"""
        service = NotificationService(self.env.app)
        await service.emit(
            DbBackupFailedPayload(error_message="disk full"),
            source_key=f"alert-{next(_event_numbers)}",
            server_id=server_id,
        )
        await service.runtime.drain(10)
        return self.env.telegram.take_recipients()

    async def toggle_admin(self, user_id: int) -> None:
        response = await self.request("POST", f"/admins/{user_id}/toggle")
        assert response.status_code == 200, response.text


@pytest.fixture
async def routes(live_env: AppEnv, api: httpx2.AsyncClient) -> RouteApi:
    await live_env.add_user(1, 2, 3, is_admin=True)
    await live_env.add_user(9)
    live_env.app.state.admin_ids = {1, 2, 3}
    return RouteApi(live_env, api)


async def test_default_sends_to_every_admin(routes: RouteApi):
    admins = (await routes.load())["admins"]
    assert admins == [{"id": i, "name": f"user{i}"} for i in (1, 2, 3)]
    assert await routes.selected() == []
    assert await routes.alert() == [1, 2, 3]


async def test_selected_admins_only(routes: RouteApi):
    saved = await routes.save("admin_dm_group", admin_ids=[3, 2, 3])
    assert saved["admin_ids"] == [2, 3]
    assert await routes.alert() == [2, 3]

    await routes.save("admin_dm_group", admin_ids=[])
    assert await routes.alert() == [1, 2, 3]


async def test_former_admins_stop_receiving(routes: RouteApi):
    await routes.save("admin_dm_group", admin_ids=[2, 3])
    await routes.toggle_admin(9)
    assert await routes.alert() == [2, 3], "新增管理员不影响已指定的接收人"
    await routes.toggle_admin(2)
    assert await routes.alert() == [3]
    await routes.toggle_admin(3)
    assert await routes.alert() == [1, 9], "接收人全部失去权限时改发给全部管理员"


async def test_invalid_recipients_are_rejected(routes: RouteApi):
    response = await routes.try_save("admin_dm_group", admin_ids=[777])
    assert response.status_code == 400
    assert "777" in response.json()["detail"]
    for invalid in ([0], [-5], ["x"], list(range(1, 102))):
        response = await routes.try_save("admin_dm_group", admin_ids=invalid)
        assert response.status_code == 422, invalid


async def test_escalation_uses_selected_admins(routes: RouteApi):
    chat: dict[str, Any] = {"target_chat_id": CHAT, "admin_ids": [2]}
    await routes.save("chat_or_channel", escalate_admin_dm=True, **chat)
    assert await routes.alert() == [CHAT, 2]

    saved = await routes.save("chat_or_channel", **chat)
    assert saved["admin_ids"] == [], "没有私聊时不保留接收人"
    assert await routes.alert() == [CHAT]


async def expire_account(routes: RouteApi) -> dict[int, list[str]]:
    """让用户 9 的账号到期封禁，再在宽限期结束后删除；按会话返回收到的消息。"""
    env = routes.env
    server_id, media = await env.add_media_server("emby", name="影音 & 服务器")
    media_id = media.add_user("nine")
    now = utc_now()
    await env.add_account(9, server_id, media_id)
    await env.update_account(9, server_id, expires_at=now - timedelta(minutes=1))
    assert await env.account_call("ban_expired_account", 9, server_id) == "banned"
    await env.update_account(9, server_id, delete_at=now - timedelta(minutes=1))
    result = await env.account_call("delete_expired_banned_account", 9, server_id)
    assert result == "deleted"
    await NotificationService(env.app).runtime.drain(10)

    messages: dict[int, list[str]] = {}
    for name, args, kwargs in env.telegram.calls:
        if name == "send_message":
            messages.setdefault(kwargs["chat_id"], []).append(str(args or kwargs))
    return messages


async def test_admins_get_their_own_version_of_expiry_notices(
    routes: RouteApi, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        routes.env.telegram, "get_user_name", AsyncMock(return_value="<b>小明</b>")
    )
    await routes.save("admin_dm_group", category="account_lifecycle", admin_ids=[2])
    messages = await expire_account(routes)

    assert messages.keys() == {2, 9}
    assert len(messages[2]) == len(messages[9]) == 2
    for text_ in messages[2]:
        assert "您" not in text_
        assert "tg://user?id=9" in text_ and "&lt;b&gt;小明&lt;/b&gt;" in text_
        assert "u9" in text_ and "影音 &amp; 服务器" in text_
    for text_ in messages[9]:
        assert "tg://user" not in text_ and "小明" not in text_
    banned, deleted = messages[9]
    assert "您的媒体账号因有效期到期未续期已被禁用" in banned
    assert "媒体账号已删除" in deleted


async def test_admins_get_one_notice_about_themselves(routes: RouteApi):
    """本人也是接收通知的管理员时只发一份，其他管理员和群组照常。"""
    env = routes.env

    async def adjust(user_id: int) -> list[int]:
        """调整积分，返回收到通知的会话。"""
        env.telegram.calls.clear()
        async with async_session() as session:
            result = await UserService(env.app, session).change_user_score(user_id, 5)
        assert result.success
        await NotificationService(env.app).runtime.drain(10)
        calls = env.telegram.calls
        return sorted(
            kwargs["chat_id"] for name, _, kwargs in calls if name == "send_message"
        )

    await routes.save("admin_dm_group", category="account_lifecycle")
    assert await adjust(2) == [1, 2, 3]
    assert await adjust(9) == [1, 2, 3, 9]
    await routes.save("admin_dm_group", category="account_lifecycle", admin_ids=[2])
    assert await adjust(2) == [2]
    await routes.save(
        "chat_or_channel", category="account_lifecycle", target_chat_id=CHAT
    )
    assert await adjust(2) == [CHAT, 2]


async def test_expired_admin_gets_the_notice_written_for_users(routes: RouteApi):
    await routes.toggle_admin(9)
    await routes.save("admin_dm_group", category="account_lifecycle", admin_ids=[2, 9])
    messages = await expire_account(routes)
    assert {chat: len(texts) for chat, texts in messages.items()} == {2: 2, 9: 2}
    assert "您的媒体账号" in messages[9][0] and "您" not in messages[2][0]


async def test_expiry_notices_go_only_to_the_user_by_default(routes: RouteApi):
    assert (await expire_account(routes)).keys() == {9}


async def test_admin_notice_is_sent_when_name_is_unknown(
    routes: RouteApi, monkeypatch: pytest.MonkeyPatch
):
    lookup = AsyncMock(side_effect=ConnectionError)
    monkeypatch.setattr(routes.env.telegram, "get_user_name", lookup)
    await routes.save("admin_dm_group", category="account_lifecycle", admin_ids=[2])
    messages = await expire_account(routes)
    assert len(messages[2]) == 2 and all("ID 9" in text_ for text_ in messages[2])


async def test_server_route_overrides_global(routes: RouteApi):
    first = await routes.env.add_server(name="first")
    second = await routes.env.add_server(name="second")
    await routes.save("admin_dm_group", admin_ids=[1])
    await routes.save("admin_dm_group", admin_ids=[3], server_id=first)

    assert await routes.alert() == [1]
    assert await routes.alert(first) == [3]
    assert await routes.alert(second) == [], "一分钟内的同类告警合并到汇总，不重复私聊"

    await routes.save("admin_dm_group", category="account_lifecycle", admin_ids=[2])
    servers = (await routes.load())["servers"]
    inherited = next(s for s in servers if s["server_id"] == first)["categories"][
        "account_lifecycle"
    ]
    assert inherited["source"] == "global"
    assert inherited["effective"]["admin_ids"] == [2]


async def test_test_message_reports_recipients(routes: RouteApi):
    async def send(**fields: Any) -> httpx2.Response:
        body = {"category": OPS, **fields}
        return await routes.request("POST", "/notifications/test", json=body)

    response = await send(target_type="admin_dm_group", admin_ids=[3])
    assert response.json()["delivered_targets"] == ["admin_dm:3"]
    response = await send(
        target_type="chat_or_channel",
        target_chat_id=CHAT,
        escalate_admin_dm=True,
        admin_ids=[2],
    )
    assert response.json()["delivered_targets"] == [f"chat:{CHAT}", "admin_dm:2"]
    response = await send(target_type="admin_dm_group", admin_ids=[9])
    assert response.status_code == 400


async def test_bind_command_keeps_selection(routes: RouteApi):
    """用 /bind 改绑话题时保留已选的接收人。"""
    server_id = await routes.env.add_server(name="arr", server_type="sonarr")
    chat: dict[str, Any] = {
        "target_chat_id": -5,
        "escalate_admin_dm": True,
        "admin_ids": [2],
    }
    await routes.save("chat_or_channel", **chat)
    await routes.save("chat_or_channel", server_id=server_id, **chat)
    handler = inspect.unwrap(
        next(
            function
            for name, function in vars(bot.admin).items()
            if "bind" in name and inspect.iscoroutinefunction(function)
        )
    )

    for groups in ((None, None, None, OPS), (None, str(server_id), "ops", None)):
        message = MagicMock(chat_id=-1007, reply=AsyncMock(), respond=AsyncMock())
        message.pattern_match.group = lambda index, groups=groups: groups[index - 1]
        message.pattern_match.groups = lambda groups=groups: groups
        message.message.reply_to = SimpleNamespace(
            forum_topic=True, reply_to_top_id=8, reply_to_msg_id=8
        )
        async with async_session() as session:
            available = {"event": message, "session": session, "app": routes.env.app}
            parameters = inspect.signature(handler).parameters
            await handler(**{name: available.get(name) for name in parameters})

    saved = await routes.load()
    changed = [r for r in saved["global_routes"] if r["category"] == OPS]
    changed += saved["server_routes"]
    assert len(changed) == 2
    for route in changed:
        assert route["target_topic_id"] == 8
        assert route["escalate_admin_dm"]
        assert route["admin_ids"] == [2]


@pytest.mark.parametrize("stored", ['{"a":1}', "x", '[true,"2",null,-1]'])
async def test_corrupt_selection_falls_back_to_everyone(routes: RouteApi, stored: str):
    await routes.save("admin_dm_group", admin_ids=[2])
    async with async_session() as session:
        await session.execute(
            text("UPDATE notification_routes SET admin_ids_json = :stored"),
            {"stored": stored},
        )
        await session.commit()
    assert await routes.selected() == []
    assert await routes.alert() == [1, 2, 3]

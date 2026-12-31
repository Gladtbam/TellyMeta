"""管理员停用与恢复媒体账号、登录告警按钮、用户查询，以及服务器的对外地址。"""

import re
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from telethon import events
from telethon.extensions import html as telethon_html

from bot.media import login_alert_handler
from core.database import async_session
from core.time_utils import utc_now
from core.url_utils import is_public_http_url
from models.nginx import Nginx
from models.orm import NotificationRoute
from models.schemas import ServerCreate
from repositories.server_repo import ServerRepository
from services import server_clients
from services.accounts.moderation import AccountModeration
from services.login_alert_service import CALLBACK_PATTERN
from services.notification_service import NotificationService
from services.server_service import ServerService
from services.traffic_service import TrafficService
from services.user_lookup_service import PAGE_SIZE
from tests.support import (
    GIB,
    MEDIA_KINDS,
    NSFW_LIBRARY,
    AppEnv,
    FakeMediaServer,
    login,
)
from tests.test_security_lock import (
    BANNED,
    SUSPENDED,
    UNLOCK_ATTEMPTS,
    new_password,
    reset_password,
)

ADMIN, OTHER_ADMIN, ME = 1, 2, 9


async def moderate(env: AppEnv, action: str, server_id: int, **kwargs: Any) -> Any:
    async with async_session() as session:
        service = AccountModeration(env.app, session)
        return await getattr(service, action)(
            ME, server_id, operator_name="小王", **kwargs
        )


async def add_member(
    env: AppEnv, kind: Any = "emby", *, disabled: bool = False, **fields: Any
) -> tuple[int, FakeMediaServer, str]:
    server_id, media = await env.add_media_server(kind)
    media_id = media.add_user("me", disabled=disabled)
    await env.add_account(ME, server_id, media_id, **fields)
    return server_id, media, media_id


# ---------- 停用与恢复 ----------


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_suspend_then_restore(env: AppEnv, kind: str):
    server_id, media, media_id = await add_member(env, kind)

    result = await moderate(env, "suspend", server_id, reason="共享账号")

    assert result.success, result.message
    assert media.is_disabled(media_id)
    assert media.user(media_id)["token"] is None
    assert (await env.get_account(ME, server_id)).is_admin_suspended
    assert not (await moderate(env, "suspend", server_id)).success
    [notice] = env.notified("AdminUserActionPayload")
    assert notice.user_id == ME
    assert (notice.payload.action_type, notice.payload.reason) == (
        "suspend",
        "共享账号",
    )

    result = await moderate(env, "restore", server_id)

    assert result.success, result.message
    assert media.can_login(media_id)
    assert not (await env.get_account(ME, server_id)).is_admin_suspended
    assert not (await moderate(env, "restore", server_id)).success
    assert [n.payload.action_type for n in env.notified("AdminUserActionPayload")] == [
        "suspend",
        "restore",
    ]


@pytest.mark.parametrize("attempt", [*UNLOCK_ATTEMPTS, "重置密码"])
async def test_only_admin_restores_suspended_account(env: AppEnv, attempt: str):
    """续期、流量重置与重置密码等操作都不能让被停用的账号恢复。"""
    state, operation, _ = UNLOCK_ATTEMPTS.get(attempt, ({}, None, False))
    server_id, media = await env.add_media_server(
        "emby",
        enable_traffic=True,
        enable_traffic_auto_suspend=True,
        traffic_quota_bytes=10 * GIB,
        allow_traffic_pack=True,
        nsfw_library_ids=NSFW_LIBRARY,
        nsfw_enabled=True,
    )
    media_id = media.add_user("a", disabled=True)
    await env.add_account(1, server_id, media_id, is_admin_suspended=True, **state)

    if operation is None:
        result = await reset_password(env, 1, server_id)
        assert new_password(result) and "联系管理员" in result.message
    else:
        result = await operation(env, server_id)

    assert getattr(result, "success", True), result
    assert media.is_disabled(media_id)
    account = await env.get_account(1, server_id)
    assert account.is_admin_suspended
    if "is_banned" in state:
        assert not account.is_banned
    if "is_traffic_suspended" in state:
        assert not account.is_traffic_suspended


@pytest.mark.parametrize("attempt", ["切换成人内容", "关闭成人内容"])
async def test_nsfw_change_applies_local_suspension(env: AppEnv, attempt: str):
    """权限是整体覆盖写入的，以本地状态为准，不沿用服务器上的「未停用」。"""
    server_id, media = await env.add_media_server(
        "emby", nsfw_library_ids=NSFW_LIBRARY, nsfw_enabled=True
    )
    media_id = media.add_user("a")
    await env.add_account(1, server_id, media_id, is_admin_suspended=True)
    await UNLOCK_ATTEMPTS[attempt][1](env, server_id)
    assert media.is_disabled(media_id)


@pytest.mark.parametrize("problem", ["down", "fail_policy", "missing_client"])
@pytest.mark.parametrize("action", ["suspend", "restore"])
async def test_nothing_changes_when_server_fails(
    env: AppEnv, action: str, problem: str
):
    suspended = action == "restore"
    server_id, media, _ = await add_member(
        env, disabled=suspended, is_admin_suspended=suspended
    )
    if problem == "missing_client":
        env.app.state.media_clients.clear()
    else:
        setattr(media, problem, True)

    result = await moderate(env, action, server_id)

    assert not result.success and "未做任何更改" in result.message
    assert (await env.get_account(ME, server_id)).is_admin_suspended is suspended
    assert not env.notified("AdminUserActionPayload")


async def test_expired_account_is_restored_by_extending(env: AppEnv):
    server_id, media, media_id = await add_member(env, disabled=True, **BANNED)

    refused = await moderate(env, "restore", server_id)
    assert not refused.success and "天数" in refused.message
    assert media.is_disabled(media_id)

    result = await moderate(env, "restore", server_id, extend_days=30)

    assert result.success, result.message
    assert media.can_login(media_id)
    account = await env.get_account(ME, server_id)
    assert not account.is_banned and account.delete_at is None
    assert timedelta(days=29) < account.expires_at - utc_now() <= timedelta(days=30)
    assert any(str(ME) in job for job in env.scheduler.jobs)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (BANNED, "过期封禁"),
        (SUSPENDED, "超流停用"),
        ({"security_locked_at": utc_now()}, "安全锁定"),
    ],
)
async def test_restore_keeps_other_restrictions(
    env: AppEnv, state: dict[str, Any], expected: str
):
    server_id, media, media_id = await add_member(
        env, disabled=True, is_admin_suspended=True, **state
    )

    result = await moderate(env, "restore", server_id)

    assert result.success and expected in result.message
    assert media.is_disabled(media_id)
    assert not (await env.get_account(ME, server_id)).is_admin_suspended
    # 已没有管理员停用，再次恢复应说明真正的原因
    assert not (await moderate(env, "restore", server_id)).success
    unlock = await moderate(env, "unlock", server_id)
    assert not unlock.success and expected in unlock.message
    assert media.is_disabled(media_id)


async def test_bound_server_admin_cannot_be_suspended(env: AppEnv):
    server_id, media, media_id = await add_member(env, is_admin_bound=True)
    result = await moderate(env, "suspend", server_id)
    assert not result.success and "管理员账号" in result.message
    assert not media.is_disabled(media_id) and not media.writes


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_unlock_clears_failed_login_count(env: AppEnv, kind: str):
    """只解除停用而不清除计数时，下一次输错密码会立即再次锁定。"""
    server_id, media, media_id = await add_member(env, kind, disabled=True)
    policy = media.user(media_id)["Policy"]
    policy["InvalidLoginAttemptCount"] = 10
    if kind == "emby":
        policy["LockedOutDate"] = 1_700_000_000

    assert (await moderate(env, "unlock", server_id)).success

    policy = media.user(media_id)["Policy"]
    assert media.can_login(media_id)
    assert policy["InvalidLoginAttemptCount"] == 0
    assert policy.get("LockedOutDate", 0) == 0


# ---------- 小程序接口 ----------


@pytest.fixture
async def admin(live_env: AppEnv) -> dict[str, str]:
    """两名管理员；返回第一位的登录凭据。"""
    await live_env.add_user(ADMIN, OTHER_ADMIN, is_admin=True)
    live_env.app.state.admin_ids = {ADMIN, OTHER_ADMIN}
    return login(ADMIN)


async def test_user_card_shows_and_changes_status(
    live_env: AppEnv, api: httpx2.AsyncClient, admin: dict[str, str]
):
    server_id, media, media_id = await add_member(live_env, disabled=True)
    card = f"/api/miniapp/admin/user/{ME}"
    status = f"{card}/accounts/{server_id}/status"

    async def get_account() -> dict[str, Any]:
        response = await api.get(card, headers=admin)
        assert response.status_code == 200, response.text
        [account] = response.json()["media_accounts"]
        return account

    async def change(headers: dict[str, str] = admin, **body: Any) -> httpx2.Response:
        return await api.post(status, json=body, headers=headers)

    assert (await get_account())["server_block"] == "disabled"
    assert (await change(action="unlock")).json()["success"]
    account = await get_account()
    assert not account["server_block"] and not account["is_admin_suspended"]

    assert (await change(login(ME), action="suspend")).status_code == 403
    assert (await change(action="restore", extend_days=0)).status_code == 422
    assert not media.is_disabled(media_id)
    assert (await change(action="suspend", reason="测试")).json()["success"]
    account = await get_account()
    assert account["is_admin_suspended"] and not account["server_block"]
    assert "管理员停用" in account["status_text"]

    # 服务器离线不影响打开用户卡片
    media.down = True
    await live_env.update_account(ME, server_id, is_admin_suspended=False)
    assert not (await get_account())["server_block"]


# ---------- 登录告警 ----------


class Alerts:
    """接收媒体服务器的登录事件，并代替管理员点击告警中的按钮。"""

    def __init__(self, env: AppEnv, api: httpx2.AsyncClient) -> None:
        self.env = env
        self.api = api
        self.kind = "emby"
        self.server_id = 0
        self.media = FakeMediaServer("emby")

    async def setup(self, kind: str) -> None:
        self.kind = kind
        self.server_id, self.media = await self.env.add_media_server(kind, name="影院")
        # 单台服务器的运维告警默认不发送
        async with async_session() as session:
            session.add(
                NotificationRoute(
                    scope_type="server",
                    server_id=self.server_id,
                    category="ops_alert",
                    target_type="admin_dm_group",
                )
            )
            await session.commit()

    async def _post(self, event: str, fields: dict[str, Any]) -> None:
        body = (
            {
                "Title": "t",
                "Date": "2026-12-01T00:00:00Z",
                "Event": event,
                "Severity": "Warn",
                "Server": {"Name": "影院", "Id": "s", "Version": "4.9"},
                **fields,
            }
            if self.kind == "emby"
            else {
                "ServerId": uuid.uuid4().hex,
                "ServerName": "影院",
                "ServerVersion": "10.11.0",
                "ServerUrl": "http://media.test",
                "NotificationType": event,
                **fields,
            }
        )
        response = await self.api.post(
            f"/webhook/{self.kind}", params={"token": "影院-token"}, json=body
        )
        assert response.status_code < 300, response.text
        await self.env.settle()
        await NotificationService(self.env.app).runtime.drain(10)

    async def lock_out(self, media_id: str, name: str = "u9") -> None:
        user = {"Name": name, "Id": media_id}
        if self.kind == "emby":
            return await self._post("user.lockedout", {"User": user})
        fields = {"NotificationUsername": name, "UserId": media_id.replace("-", "")}
        return await self._post("UserLockedOut", fields)

    async def fail_logins(self, name: str, times: int = 3) -> None:
        for _ in range(times):
            if self.kind == "emby":
                device = {"LastUserName": name, "Name": "<b>TV</b>", "AppName": "app"}
                await self._post("user.authenticationfailed", {"DeviceInfo": device})
            else:
                fields = {"Username": name, "DeviceName": "<b>TV</b>", "App": "app"}
                await self._post("AuthenticationFailure", fields)

    def card(self) -> tuple[str, list[str], list[str]]:
        """最近一条告警：内容、回调数据与链接。"""
        sent = [
            kwargs
            for name, _, kwargs in self.env.telegram.calls
            if name == "send_message" and kwargs["chat_id"] == ADMIN
        ]
        rows = sent[-1].get("buttons") or []
        buttons = [button for row in rows for button in row]
        callbacks = [b.type.data.decode() for b in buttons if hasattr(b.type, "data")]
        links = [b.type.url for b in buttons if hasattr(b.type, "url")]
        return str(sent[-1]), callbacks, links

    async def press(self, data: str, admin_id: int = ADMIN) -> Any:
        assert len(data.encode()) <= 64
        event = MagicMock(spec=events.CallbackQuery.Event, sender_id=admin_id)
        event.pattern_match = re.match(CALLBACK_PATTERN, data.encode())
        assert event.pattern_match
        event.answer, event.edit = AsyncMock(), AsyncMock()
        text, entities = telethon_html.parse("设备: <code>&lt;b&gt;TV</code>")
        event.get_message = AsyncMock(
            return_value=SimpleNamespace(message=text, entities=entities)
        )
        await login_alert_handler(self.env.app, event)
        return event


def shown_actions(event: Any) -> list[str]:
    """点击后告警上的操作按钮。"""
    rows = event.edit.await_args.kwargs["buttons"] or []
    kinds = [button.type for row in rows for button in row]
    return [k.data.decode().split("_")[1] for k in kinds if hasattr(k, "data")]


@pytest.fixture(params=MEDIA_KINDS)
async def alerts(
    live_env: AppEnv,
    api: httpx2.AsyncClient,
    admin: dict[str, str],
    request: pytest.FixtureRequest,
) -> Alerts:
    alerts = Alerts(live_env, api)
    await alerts.setup(request.param)
    return alerts


async def test_locked_out_account_is_handled_from_alert(alerts: Alerts):
    media_id = alerts.media.add_user("me", disabled=True)
    await alerts.env.add_account(ME, alerts.server_id, media_id)
    await alerts.lock_out(media_id)

    _, [unlock, suspend], [link] = alerts.card()
    assert unlock.startswith("mua_unlock_") and suspend.startswith("mua_suspend_")
    assert link.endswith(f"?startapp=user_info_{ME}")

    denied = await alerts.press(unlock, admin_id=ME)
    denied.edit.assert_not_awaited()
    assert alerts.media.is_disabled(media_id)

    event = await alerts.press(unlock)
    assert alerts.media.can_login(media_id)
    assert shown_actions(event) == ["suspend"]
    # 原内容按纯文本保留，设备名中的标记不会生效
    text = event.edit.await_args.args[0]
    assert "<code>&lt;b&gt;TV</code>" in text and "已解除" in text

    # 另一位管理员停用后，旧告警上的「解除锁定」不应使账号恢复
    event = await alerts.press(suspend, admin_id=OTHER_ADMIN)
    assert shown_actions(event) == ["restore"]
    event = await alerts.press(unlock)
    assert event.answer.await_args.kwargs["alert"]
    assert shown_actions(event) == ["restore"]
    assert alerts.media.is_disabled(media_id)
    assert (await alerts.env.get_account(ME, alerts.server_id)).is_admin_suspended


async def test_alert_stays_when_server_is_offline(alerts: Alerts):
    media_id = alerts.media.add_user("me", disabled=True)
    await alerts.env.add_account(ME, alerts.server_id, media_id)
    await alerts.lock_out(media_id)
    _, [unlock, _], _ = alerts.card()
    alerts.media.down = True

    event = await alerts.press(unlock)

    assert event.answer.await_args.kwargs["alert"]
    event.edit.assert_not_awaited()


async def test_unmanaged_account_is_handled_on_server(alerts: Alerts):
    media_id = alerts.media.add_user("guest", disabled=True)
    await alerts.lock_out(media_id, "guest")

    text, [unlock, suspend], links = alerts.card()
    assert "不是由本程序管理" in text and not links
    assert shown_actions(await alerts.press(unlock)) == ["suspend"]
    assert alerts.media.can_login(media_id)
    assert shown_actions(await alerts.press(suspend)) == ["restore"]
    assert alerts.media.is_disabled(media_id)


async def test_failed_logins_offer_actions_for_known_accounts(alerts: Alerts):
    media_id = alerts.media.add_user("u9")
    await alerts.env.add_account(ME, alerts.server_id, media_id)
    await alerts.fail_logins("U9")

    _, [suspend], [link] = alerts.card()
    assert link.endswith(str(ME))
    assert shown_actions(await alerts.press(suspend)) == ["restore"]
    assert alerts.media.is_disabled(media_id)


@pytest.mark.parametrize("name", ["nobody", "u_", "%", ""])
async def test_failed_logins_of_unknown_names_have_no_buttons(
    alerts: Alerts, name: str
):
    media_id = alerts.media.add_user("u9")
    await alerts.env.add_account(ME, alerts.server_id, media_id)
    await alerts.fail_logins(name)
    _, callbacks, links = alerts.card()
    assert not callbacks and not links


async def test_alert_explains_expired_account(alerts: Alerts):
    """过期账号反复登录也会触发告警，应说明原因，且不提供无效的解锁按钮。"""
    media_id = alerts.media.add_user("u9", disabled=True)
    await alerts.env.add_account(ME, alerts.server_id, media_id, **BANNED)
    await alerts.lock_out(media_id)
    text, callbacks, _ = alerts.card()
    assert "已过期封禁" in text
    assert [item.split("_")[1] for item in callbacks] == ["suspend"]


def reminders(alerts: Alerts) -> list[str]:
    return [
        str(kwargs)
        for _, args, kwargs in alerts.env.telegram.calls
        if ME in (kwargs.get("chat_id"), *args) and "已被登录锁定" in str(kwargs)
    ]


async def test_member_is_told_how_to_unlock(alerts: Alerts):
    media_id = alerts.media.add_user("me")
    await alerts.env.add_account(ME, alerts.server_id, media_id)
    alerts.media.fail_logins(media_id)

    await alerts.lock_out(media_id)
    await alerts.lock_out(media_id)

    [text] = reminders(alerts)
    assert "影院" in text and "u9" in text and "重置密码" in text
    assert ("自动解除" in text) == (alerts.kind == "emby")
    assert "用户可自行重置密码解锁" in alerts.card()[0]


@pytest.mark.parametrize("way", ["重置密码", "管理员解锁"])
async def test_member_is_told_again_after_unlock(alerts: Alerts, way: str):
    media_id = alerts.media.add_user("me")
    await alerts.env.add_account(ME, alerts.server_id, media_id)
    await alerts.lock_out(media_id)
    if way == "重置密码":
        assert (await reset_password(alerts.env, ME, alerts.server_id)).success
    else:
        assert (await moderate(alerts.env, "unlock", alerts.server_id)).success
    before = len(reminders(alerts))

    await alerts.lock_out(media_id)

    assert len(reminders(alerts)) == before + 1


@pytest.mark.parametrize("state", [BANNED, SUSPENDED, {"is_admin_suspended": True}])
async def test_no_reminder_when_reset_cannot_help(
    alerts: Alerts, state: dict[str, Any]
):
    media_id = alerts.media.add_user("me", disabled=True)
    await alerts.env.add_account(ME, alerts.server_id, media_id, **state)
    await alerts.lock_out(media_id)
    assert not reminders(alerts)
    assert "自行重置密码解锁" not in alerts.card()[0]


# ---------- 用户查询 ----------


async def test_user_lookup(
    live_env: AppEnv, api: httpx2.AsyncClient, admin: dict[str, str]
):
    server_id, media = await live_env.add_media_server("emby", name="影院")
    now = utc_now()
    states: dict[int, dict[str, Any]] = {
        30: {"expires_at": now + timedelta(days=3)},
        31: {"expires_at": now + timedelta(days=1), "is_admin_suspended": True},
        32: {"expires_at": now - timedelta(days=1), "is_banned": True},
        33: {"expires_at": now + timedelta(days=2), "is_traffic_suspended": True},
        34: {"expires_at": now + timedelta(days=4), "security_locked_at": now},
    }
    for user_id, fields in states.items():
        await live_env.add_account(
            user_id, server_id, media.add_user(f"m{user_id}"), **fields
        )
    await live_env.add_user(50)  # 没有媒体账号
    live_env.telegram.members = {31, 50}

    async def find(query: str = "", **params: Any) -> list[int]:
        response = await api.get(
            "/api/miniapp/admin/users", params={"query": query, **params}, headers=admin
        )
        assert response.status_code == 200, response.text
        return [item["user_id"] for item in response.json()["items"]]

    assert await find() == [32, 31, 33, 30, 34]
    assert await find("U3") == [32, 31, 33, 30, 34]
    assert await find("u32") == [32]
    assert await find("50") == [50]
    assert await find("user31") == [31]
    assert await find("@name50") == [50]
    assert await find("https://t.me/name50") == [50]
    assert await find("%") == await find("_") == await find("无此人") == []
    assert await find("9" * 40) == []
    expected = {
        "active": [30],
        "admin_suspended": [31],
        "expired": [32],
        "traffic_suspended": [33],
        "security_locked": [34],
    }
    for state, user_ids in expected.items():
        assert await find(state=state) == user_ids, state
        assert await find("u3", state=state) == user_ids, state
    assert await find("user31", state="active") == []

    response = await api.get("/api/miniapp/admin/users", headers=login(30))
    assert response.status_code == 403

    # Telegram 查询失败时仍可按账号名与 ID 搜索
    live_env.telegram.find_users = AsyncMock(side_effect=ConnectionError)  # type: ignore[method-assign]
    assert await find("u32") == [32]
    assert await find("50") == [50]


async def test_user_lookup_pages(
    live_env: AppEnv, api: httpx2.AsyncClient, admin: dict[str, str]
):
    server_id, media = await live_env.add_media_server("emby")
    total = PAGE_SIZE + 5
    for user_id in range(100, 100 + total):
        await live_env.add_account(user_id, server_id, media.add_user(f"m{user_id}"))
    seen: list[int] = []
    more = True
    while more and len(seen) < total:
        response = await api.get(
            "/api/miniapp/admin/users", params={"offset": len(seen)}, headers=admin
        )
        page = response.json()
        seen += [item["user_id"] for item in page["items"]]
        more = page["has_more"]
    assert not more
    assert sorted(seen) == list(range(100, 100 + total))


# ---------- 对外地址 ----------


async def test_members_see_public_address(
    live_env: AppEnv, api: httpx2.AsyncClient, admin: dict[str, str]
):
    server_id, media, _ = await add_member(live_env)

    async def save(public_url: str) -> bool:
        response = await api.patch(
            f"/api/settings/servers/{server_id}",
            json={"public_url": public_url},
            headers=admin,
        )
        return response.status_code < 400 and response.json()["success"]

    assert not await save("emby.example.com")
    assert await save(" https://emby.example.com/ ")

    async def shown_address() -> str:
        me = (await api.get("/api/miniapp/me", headers=login(ME))).json()
        return me["media_accounts"][0]["server_url"]

    assert await shown_address() == "https://emby.example.com"
    message = (await reset_password(live_env, ME, server_id)).message
    assert "https://emby.example.com" in message and "media.test" not in message
    assert media.writes  # 仍通过访问地址连接服务器

    assert await save("")
    assert await shown_address() == "http://media.test"


async def test_new_server_keeps_public_address(live_env: AppEnv):
    def server(public_url: str) -> ServerCreate:
        return ServerCreate(
            name="影院",
            server_type="emby",
            url="http://192.168.1.5:8096",
            public_url=public_url,
            api_key="key",
            is_enabled=False,
        )

    async with async_session() as session:
        service = ServerService(live_env.app, session)
        with_error = await service.add_server(server("emby.example.com"))
        assert not with_error.success and "对外地址" in with_error.message
        assert (await service.add_server(server("https://emby.example.com/"))).success
        [saved] = await ServerRepository(session).get_all()
    assert saved.url == "http://192.168.1.5:8096"
    assert saved.public_url == saved.display_url == "https://emby.example.com"


async def test_traffic_is_matched_by_either_address(live_env: AppEnv):
    first, _ = await live_env.add_media_server(
        "emby", url="http://192.168.1.5:8096", public_url="https://emby.example.com"
    )
    second, _ = await live_env.add_media_server(
        "jellyfin", url="http://192.168.1.5:8920", public_url="https://jf.example.com"
    )
    service = TrafficService(app=live_env.app)

    async def find(host: str) -> int | None:
        entry = Nginx(
            timestamp=utc_now(),
            method="GET",
            url="/Videos/1/stream.mkv",
            status=200,
            body_bytes_sent=1,
            host=host,
        )
        server = await service._resolve_server(entry)
        return server.id if server else None

    assert await find("emby.example.com") == first
    assert await find("jf.example.com:443") == second
    assert await find("other.example.com") is None


@pytest.mark.parametrize(
    ("url", "is_public"),
    [
        ("https://emby.example.com", True),
        ("http://8.8.8.8:8096", True),
        ("http://127.0.0.1:8096", False),
        ("http://192.168.1.5:8096", False),
        ("http://[::1]:8096", False),
        ("http://localhost:8096", False),
        ("http://emby:8096", False),
        ("http://nas.local:8096", False),
    ],
)
def test_lan_servers_bypass_proxy(
    monkeypatch: pytest.MonkeyPatch, url: str, is_public: bool
):
    """代理服务器访问不到内网地址；经过代理时，容器主机名也无法解析。"""
    assert is_public_http_url(url) is is_public
    used: list[Any] = []
    monkeypatch.setattr(
        server_clients,
        "get_settings",
        lambda: SimpleNamespace(proxy="http://proxy.test:8080"),
    )
    monkeypatch.setattr(
        server_clients.httpx2, "AsyncClient", lambda **kwargs: used.append(kwargs)
    )
    server_clients.create_http_client(url)
    assert bool(used[0]["proxy"]) is is_public


@pytest.mark.parametrize("flag", ["is_admin_suspended", "is_traffic_suspended"])
async def test_suspended_member_cannot_start_over(env: AppEnv, flag: str):
    """删除账号后重新注册会清除停用状态，因此停用期间不能自行删除。"""
    server_id, media = await env.add_media_server("emby", registration_mode="open")
    media_id = media.add_user("u9", disabled=True)
    await env.add_account(9, server_id, media_id, **{flag: True})
    result = await env.account_call("delete_account", 9, server_id)
    assert not result.success
    assert "停用" in result.message
    assert media.has_user(media_id)
    assert await env.find_account(9, server_id) is not None


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
@pytest.mark.parametrize("is_auto", [False, True])
async def test_renewal_keeps_accounts_disabled_on_the_media_server(
    env: AppEnv, kind: str, is_auto: bool
):
    """管理员直接在媒体服务器后台停用的账号，续期不能把它恢复。"""
    server_id, media = await env.add_media_server(kind)
    media_id = media.add_user("u9", disabled=True)
    soon = utc_now() + (-timedelta(seconds=5) if is_auto else timedelta(days=1))
    await env.add_account(9, server_id, media_id, expires_at=soon, auto_renew=True)
    if is_auto:
        await env.account_call("try_auto_renew_account", 9, server_id)
    else:
        assert (await env.account_call("renew", 9, server_id, True)).success
    account = await env.find_account(9, server_id)
    assert account is not None
    assert account.expires_at > utc_now() + timedelta(days=5)
    assert media.is_disabled(media_id)


async def test_renewal_still_restores_expired_and_locked_out_accounts(env: AppEnv):
    server_id, media = await env.add_media_server("jellyfin")
    expired = media.add_user("u8", disabled=True)
    locked = media.add_user("u9", disabled=True)
    media.users[media._key(locked)]["Policy"] |= {
        "LoginAttemptsBeforeLockout": 3,
        "InvalidLoginAttemptCount": 3,
    }
    past = utc_now() - timedelta(days=1)
    await env.add_account(8, server_id, expired, expires_at=past, is_banned=True)
    await env.add_account(9, server_id, locked)
    for user_id, media_id in ((8, expired), (9, locked)):
        assert (await env.account_call("renew", user_id, server_id, True)).success
        assert not media.is_disabled(media_id)

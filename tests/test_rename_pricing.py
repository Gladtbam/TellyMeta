"""修改用户名的收费：按服务器定价，安全锁定的账号可以免费修改一次。"""

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest

from core.database import async_session
from core.time_utils import utc_now
from models.orm import ServerInstance, TelegramUser
from repositories.config_repo import ConfigRepository
from repositories.score_repo import ScoreRepository
from services.notification_renderer import NotificationRenderer
from tests.deployment import BEFORE_ENCRYPTION, Deployment
from tests.support import MEDIA_KINDS, AppEnv, FakeMediaServer, login

ME = 9
BEFORE_PRICING = "f6b7d8e9a0c1"
CHARGE, REFUND = ("rename", -30, 70, "影院"), ("rename", 30, 100, "影院")


class Member:
    """一名有 100 积分、在「影院」有账号 ``u9`` 的成员。"""

    def __init__(self, env: AppEnv, api: httpx2.AsyncClient) -> None:
        self.env = env
        self.api = api
        self.server_id = 0
        self.media = FakeMediaServer("emby")
        self.media_id = ""

    async def join(self, kind: str = "emby", **price: Any) -> None:
        price = price or {"rename_points_mode": "fixed", "rename_points_fixed": 30}
        self.server_id, self.media = await self.env.add_media_server(
            kind, name="影院", **price
        )
        self.media_id = self.media.add_user("u9")
        await self.env.add_user(ME, score=100)
        await self.env.add_account(ME, self.server_id, self.media_id)

    async def rename(self, name: str) -> tuple[bool, str]:
        response = await self.api.post(
            f"/api/miniapp/accounts/{self.server_id}/rename",
            headers=login(ME),
            json={"media_name": name},
        )
        assert response.status_code == 200, response.text
        return response.json()["success"], response.json()["message"]

    async def offer(self) -> tuple[bool, int, int, bool]:
        """小程序显示的 ``(能否改名, 价格, 原价, 是否使用免费机会)``。"""
        response = await self.api.get("/api/miniapp/me", headers=login(ME))
        (account,) = response.json()["media_accounts"]
        return (
            account["rename_open"],
            account["rename_points_cost"],
            account["base_rename_points_cost"],
            account["free_rename"],
        )

    async def records(self) -> list[tuple[str, int, int, str]]:
        async with async_session() as session:
            rows = await ScoreRepository(session).list_records(ME, limit=50)
            user = await session.get(TelegramUser, ME)
        records = [(r.reason, r.delta, r.balance, r.detail) for r in reversed(rows)]
        assert user is not None
        assert user.score == (records[-1][2] if records else 100)
        return records

    @property
    def name(self) -> str:
        return self.media.user(self.media_id)["Name"]


@pytest.fixture
def member(env: AppEnv, api: httpx2.AsyncClient) -> Member:
    return Member(env, api)


# --- 收费 ---


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_rename_costs_points(member: Member, kind: str):
    await member.join(kind)
    assert await member.offer() == (True, 30, 30, False)
    assert (await member.rename("nine"))[0]
    assert member.name == "nine"
    assert await member.records() == [CHARGE]


async def test_default_price_follows_the_renewal_price(member: Member):
    ConfigRepository.cache |= {
        ConfigRepository.KEY_POINTS_RENEW_MODE: "fixed",
        ConfigRepository.KEY_POINTS_RENEW_FIXED: "200",
    }
    server_id = await member.env.add_server(server_type="emby", name="默认")
    async with async_session() as session:
        server = await session.get(ServerInstance, server_id)
        assert server is not None
        price = (server.rename_points_mode, server.rename_points_ratio)
    assert price == ("ratio", 0.2)
    await member.join(rename_points_mode=price[0], rename_points_ratio=price[1])
    assert await member.offer() == (True, 40, 40, False)
    assert (await member.rename("nine"))[0]
    assert await member.records() == [("rename", -40, 60, "影院")]


async def test_discount_applies_to_ratio_prices_only(member: Member):
    now = int(utc_now().timestamp())
    ConfigRepository.cache |= {
        ConfigRepository.KEY_POINTS_RENEW_MODE: "fixed",
        ConfigRepository.KEY_POINTS_RENEW_FIXED: "200",
        ConfigRepository.KEY_POINTS_DISCOUNT_ENABLED: "true",
        ConfigRepository.KEY_POINTS_DISCOUNT_RATE: "0.5",
        ConfigRepository.KEY_POINTS_DISCOUNT_END_AT: str(now + 3600),
        ConfigRepository.KEY_POINTS_DISCOUNT_APPLY_RENAME: "true",
    }
    await member.join(rename_points_mode="ratio", rename_points_ratio=0.2)
    assert await member.offer() == (True, 20, 40, False)
    assert (await member.rename("nine"))[0]
    assert await member.records() == [("rename", -20, 80, "影院")]

    ConfigRepository.cache[ConfigRepository.KEY_POINTS_DISCOUNT_APPLY_RENAME] = "false"
    assert await member.offer() == (True, 40, 40, False)


async def test_not_enough_points(member: Member):
    await member.join(rename_points_mode="fixed", rename_points_fixed=101)
    success, message = await member.rename("nine")
    assert not success and "积分不足" in message and "101" in message
    assert member.name == "u9" and not await member.records()


async def test_refused_names_cost_nothing(member: Member):
    await member.join()
    member.media.add_user("Bob")
    for name in ("bob", "u9", "a.b", ""):
        assert not (await member.rename(name))[0], name
    member.media.user(member.media_id)["Name"] = "backend"
    assert (await member.rename("backend"))[0], "同步后台改过的名字不收费"
    assert not await member.records()


async def test_failed_rename_is_refunded(
    member: Member, monkeypatch: pytest.MonkeyPatch
):
    await member.join()
    client = member.env.app.state.media_clients[member.server_id]
    failing = AsyncMock(side_effect=httpx2.ReadTimeout("no reply"))
    monkeypatch.setattr(client, "_update_user", failing)
    assert not (await member.rename("nine"))[0]
    assert await member.records() == [CHARGE, REFUND]


async def test_retry_after_a_lost_reply_is_charged_once(member: Member):
    await member.join()
    client = member.env.app.state.media_clients[member.server_id]
    update = client._update_user

    async def lose_reply(*args: Any) -> None:
        await update(*args)
        raise httpx2.ReadTimeout("no reply")

    client._update_user = lose_reply
    results = await asyncio.gather(member.rename("nine"), member.rename("nine"))
    assert sorted(success for success, _ in results) == [False, True]
    assert member.name == "nine"
    assert await member.records() == [CHARGE]


async def test_switches(member: Member):
    """关闭积分改名后只有免费的能改；关闭整个积分体系时不收费。"""
    await member.join()
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_POINTS_RENAME] = "false"
    assert (await member.offer())[0] is False
    success, message = await member.rename("nine")
    assert not success and "已关闭积分改名" in message and member.name == "u9"

    await member.env.update_account(ME, member.server_id, free_rename=True)
    assert await member.offer() == (True, 0, 0, True)
    assert (await member.rename("nine"))[0]
    assert (await member.offer())[0] is False

    await member.env.update_account(ME, member.server_id, free_rename=True)
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_POINTS] = "false"
    assert await member.offer() == (True, 0, 0, False)
    assert (await member.rename("ten"))[0]
    assert (await member.env.get_account(ME, member.server_id)).free_rename
    assert not await member.records()


async def test_admin_can_change_the_price(member: Member):
    await member.join()
    response = await member.api.get("/api/settings/servers", headers=login(1))
    (server,) = response.json()
    assert (server["rename_points_mode"], server["rename_points_fixed"]) == (
        "fixed",
        30,
    )
    response = await member.api.patch(
        f"/api/settings/servers/{member.server_id}",
        headers=login(1),
        json={"rename_points_fixed": 0},
    )
    assert response.json()["success"], response.text
    assert await member.offer() == (True, 0, 0, False)
    response = await member.api.patch(
        f"/api/settings/servers/{member.server_id}",
        headers=login(1),
        json={"rename_points_fixed": -1},
    )
    assert response.status_code == 422


async def test_discount_scope_can_be_saved(member: Member):
    """只勾选改名也算有适用范围，保存后立即生效。"""
    await member.join(rename_points_mode="ratio", rename_points_ratio=0.2)
    scopes = ("register", "renew", "generate_code", "request", "traffic_pack")
    config = {
        "points_renew_mode": "fixed",
        "points_renew_fixed": 200,
        "points_discount_enabled": True,
        "points_discount_rate": 0.5,
        "points_discount_end_at": str(int(utc_now().timestamp()) + 3600),
        **{f"points_discount_apply_{scope}": False for scope in scopes},
    }
    for enabled, status, offer in (
        (False, 400, None),
        (True, 200, (True, 20, 40, False)),
    ):
        response = await member.api.post(
            "/api/settings/system/points",
            headers=login(1),
            json=config | {"points_discount_apply_rename": enabled},
        )
        assert response.status_code == status, response.text
        if offer:
            assert await member.offer() == offer


# --- 安全锁定后免费一次 ---


@pytest.mark.parametrize("kind", MEDIA_KINDS)
@pytest.mark.parametrize("unlock_first", [False, True])
async def test_locked_account_renames_free_once(
    member: Member, kind: str, unlock_first: bool
):
    await member.join(kind)
    await member.env.lock_all()
    assert await member.offer() == (True, 0, 0, True)
    reset = ("forget_password", ME, member.server_id)
    if unlock_first:
        assert (await member.env.account_call(*reset)).success
        assert await member.offer() == (True, 0, 0, True)

    success, message = await member.rename("nine")
    assert success and member.name == "nine"
    assert ("仍处于安全锁定" in message) is not unlock_first
    account = await member.env.get_account(ME, member.server_id)
    assert account.is_security_locked is not unlock_first
    assert member.media.is_disabled(member.media_id) is not unlock_first
    assert not await member.records()

    if not unlock_first:
        # 仍处于锁定时再次一键锁定，不会重复发放
        await member.env.lock_all()
    assert await member.offer() == (True, 30, 30, False)
    assert (await member.rename("ten"))[0]
    assert await member.records() == [CHARGE]

    await member.env.account_call(*reset)
    await member.env.lock_all()
    assert await member.offer() == (True, 0, 0, True), "解锁后再次锁定，重新发放一次"


async def test_free_chance_is_kept_when_not_used(
    member: Member, monkeypatch: pytest.MonkeyPatch
):
    """改名失败，或价格本来就是 0 时，不会用掉免费机会。"""
    await member.join()
    await member.env.lock_all()
    client = member.env.app.state.media_clients[member.server_id]
    with monkeypatch.context() as patch:
        failing = AsyncMock(side_effect=httpx2.ReadTimeout("no reply"))
        patch.setattr(client, "_update_user", failing)
        assert not (await member.rename("nine"))[0]
    assert (await member.offer())[3]

    async with async_session() as session:
        server = await session.get(ServerInstance, member.server_id)
        assert server is not None
        server.rename_points_fixed = 0
        await session.commit()
    assert await member.offer() == (True, 0, 0, False)
    assert (await member.rename("nine"))[0]
    assert (await member.env.get_account(ME, member.server_id)).free_rename
    assert not await member.records()


async def test_lock_notice_mentions_the_free_rename(member: Member):
    await member.join()
    await member.env.lock_all()
    (notice,) = member.env.notified("SecurityLockedPayload")
    text = NotificationRenderer.render(notice.payload).telegram_html
    assert "用户名" in text and "免费修改一次" in text


async def test_other_restrictions_are_not_free(member: Member):
    await member.join()
    restrictions = ("is_banned", "is_admin_suspended", "is_traffic_suspended")
    await member.env.update_account(
        ME, member.server_id, **dict.fromkeys(restrictions, True)
    )
    assert await member.offer() == (True, 30, 30, False)


# --- 升级与回退 ---


def test_upgrade_and_downgrade(deployment: Deployment):
    deployment.alembic("upgrade", BEFORE_ENCRYPTION)
    deployment.seed()
    deployment.alembic("upgrade", BEFORE_PRICING)
    deployment.query(
        "INSERT INTO telegram_users (id, score, checkin_count,"
        " consecutive_checkin_count, warning_count, last_checkin)"
        " VALUES (8, 5, 0, 0, 0, CURRENT_TIMESTAMP)"
    )
    deployment.query(
        "INSERT INTO media_user (id, server_id, media_id, media_name, expires_at,"
        " security_locked_at)"
        " VALUES (8, 1, 'locked', 'u8', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
    )

    deployment.alembic("upgrade", "head")
    chances = deployment.query("SELECT id, free_rename FROM media_user ORDER BY id")
    assert [(user_id, bool(free)) for user_id, free in chances] == [
        (7, False),
        (8, True),
    ]
    prices = deployment.query(
        "SELECT DISTINCT rename_points_mode, rename_points_fixed, rename_points_ratio"
        " FROM server_instances"
    )
    assert prices == [("ratio", 0, 0.2)]

    for reason, detail in (("rename", "影" * 256), ("rename", "影院"), ("renew", "x")):
        deployment.query(
            "INSERT INTO score_records (user_id, delta, balance, reason, detail,"
            " created_at) VALUES (7, -1, 4, :reason, :detail, CURRENT_TIMESTAMP)",
            reason=reason,
            detail=detail,
        )
    deployment.alembic("downgrade", BEFORE_PRICING)
    records = deployment.query("SELECT reason, detail FROM score_records ORDER BY id")
    assert records == [
        ("admin", "修改用户名 " + "影" * 250),
        ("admin", "修改用户名 影院"),
        ("renew", "x"),
    ]
    assert deployment.user_counts() == (2, 2)

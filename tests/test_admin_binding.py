"""绑定媒体服务器管理员账号：不参与续期、限流与删号。"""

from datetime import timedelta
from typing import Any

import pytest

from core.database import async_session
from core.time_utils import utc_now
from models.orm import ServerInstance
from services.admin_binding_service import AdminBindingService
from services.reward_service import CommunityRewardService
from services.user_service import UserService
from tests.support import GIB, MEDIA_KINDS, AppEnv, FakeMediaServer

OWNER = 1
MEMBER = 2


async def binding(method: str, env: AppEnv, *args: Any, **kwargs: Any) -> Any:
    async with async_session() as session:
        service = AdminBindingService(env.app, session)
        return await getattr(service, method)(*args, **kwargs)


async def bind(env: AppEnv, user_id: int, server_id: int, media_id: str) -> Any:
    return await binding(
        "bind", env, user_id, server_id, media_id, operator_name="tester"
    )


async def unbind(env: AppEnv, user_id: int, server_id: int) -> Any:
    return await binding("unbind", env, user_id, server_id, operator_name="tester")


@pytest.fixture(params=MEDIA_KINDS)
async def server(
    env: AppEnv, request: pytest.FixtureRequest
) -> tuple[int, FakeMediaServer, str]:
    """一台服务器、一个管理员账号，以及用户 2 的普通账号。"""
    server_id, media = await env.add_media_server(
        request.param,
        enable_traffic=True,
        enable_traffic_auto_suspend=True,
        traffic_quota_bytes=GIB,
        allow_traffic_pack=True,
    )
    root = media.add_user("root", admin=True)
    await env.add_account(MEMBER, server_id, media.add_user("member"))
    await env.add_user(OWNER)
    return server_id, media, root


async def test_bind_rules(env: AppEnv, server: tuple[int, FakeMediaServer, str]):
    server_id, _, root = server
    listed = await binding("list_accounts", env, server_id)
    assert [(a.media_name, a.owner_id, a.is_admin_bound) for a in listed] == [
        ("root", None, False)
    ]

    member_id = (await env.get_account(MEMBER, server_id)).media_id
    assert not (await bind(env, OWNER, server_id, member_id)).success, "普通账号"
    assert not (await bind(env, OWNER, server_id, "../x")).success, "非法 ID"
    assert not (await bind(env, MEMBER, server_id, root)).success, "已有普通账号"

    assert (await bind(env, OWNER, server_id, root)).success
    account = await env.get_account(OWNER, server_id)
    assert account.is_admin_bound
    assert account.media_id == root
    assert account.expires_at.year == 2099
    assert not (await bind(env, 3, server_id, root)).success, "已被他人绑定"
    assert not (await bind(env, OWNER, server_id, root)).success, "重复绑定"


async def test_bound_account_is_never_restricted(
    env: AppEnv, server: tuple[int, FakeMediaServer, str]
):
    server_id, media, root = server
    await bind(env, OWNER, server_id, root)
    media.writes.clear()

    for method, *args in (
        ("renew", True),
        ("renew", False),
        ("toggle_auto_renew", True),
        ("redeem_traffic_pack", 1),
        ("toggle_nsfw_policy",),
    ):
        result = await env.account_call(method, OWNER, server_id, *args)
        assert not result.success, method
        assert "管理员" in result.message, method

    # 即使数据被改成过期或待删除，也不能封禁或删除服务器管理员
    past = utc_now() - timedelta(days=400)
    await env.update_account(OWNER, server_id, expires_at=past, auto_renew=True)
    assert await env.account_call("ban_expired_account", OWNER, server_id) == "skipped"
    await env.account_call("calibrate_account_lifecycles")
    await env.update_account(OWNER, server_id, is_banned=True, delete_at=past)
    assert (
        await env.account_call("delete_expired_banned_account", OWNER, server_id)
        == "skipped"
    )
    assert media.has_user(root)

    async with async_session() as session:
        server_row = await session.get_one(ServerInstance, server_id)
        server_row.nsfw_enabled = False
        await session.commit()
        rewards = CommunityRewardService(env.app, session)
        eligibility = await rewards.collect_eligibility(OWNER)
        assert not eligibility.extend_targets
        assert not eligibility.traffic_targets
    await env.account_call("revoke_server_nsfw", server_id)
    assert not [path for _, path in media.writes if root in path]


async def test_lock_replaces_admin_password(
    env: AppEnv, server: tuple[int, FakeMediaServer, str]
):
    """媒体服务器不允许停用管理员，因此锁定时改为更换随机密码。"""
    server_id, media, root = server
    await bind(env, OWNER, server_id, root)

    await env.lock_all()

    assert not media.can_login(root)
    assert not media.is_disabled(root)
    assert (await env.get_account(OWNER, server_id)).is_security_locked
    assert "重置密码" in (await unbind(env, OWNER, server_id)).message
    assert (await env.account_call("forget_password", OWNER, server_id)).success
    assert not (await env.get_account(OWNER, server_id)).is_security_locked


async def test_unbind_and_delete_keep_upstream_admin(
    env: AppEnv, server: tuple[int, FakeMediaServer, str]
):
    server_id, media, root = server
    member_id = (await env.get_account(MEMBER, server_id)).media_id
    await bind(env, OWNER, server_id, root)
    assert not (await unbind(env, MEMBER, server_id)).success, "普通账号不能解绑"

    client = env.app.state.media_clients.pop(server_id)
    assert (await unbind(env, OWNER, server_id)).success, "服务器离线时也能解绑"
    assert await env.find_account(OWNER, server_id) is None
    env.app.state.media_clients[server_id] = client

    await bind(env, OWNER, server_id, root)
    for user_id in (OWNER, MEMBER):
        async with async_session() as session:
            result = await UserService(env.app, session).delete_account(user_id, "both")
        assert result.success, result.message
    assert media.has_user(root)
    assert not media.has_user(member_id)

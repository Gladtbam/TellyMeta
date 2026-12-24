"""一键停用全部媒体账号：只有重置密码能够解除锁定。"""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest

from core.database import async_session
from core.time_utils import utc_now
from models.orm import ServerInstance
from services.reward_service import CommunityRewardService
from services.security_lock_service import enforce_pending_security_locks
from tests.support import GIB, MEDIA_KINDS, NSFW_LIBRARY, AppEnv


def new_password(result: Any) -> str:
    match = re.search(r"密码: `([^`]+)`", result.message)
    assert match, result.message
    return match[1]


async def reset_password(env: AppEnv, user_id: int, server_id: int):
    return await env.account_call("forget_password", user_id, server_id)


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_lock_then_reset_password(env: AppEnv, kind: str):
    server_id, media = await env.add_media_server(kind)
    first, second = media.add_user("a"), media.add_user("b")
    await env.add_account(1, server_id, first)
    await env.add_account(2, server_id, second)

    assert (await env.lock_all()).success

    assert media.is_disabled(first)
    assert media.user(first)["token"] is None
    account = await env.get_account(1, server_id)
    assert account.is_security_locked
    assert not account.security_lock_pending
    assert sorted(n.user_id for n in env.notified("SecurityLockedPayload")) == [1, 2]  # type: ignore[type-var]
    (summary,) = env.notified("SecurityLockSummaryPayload")
    assert (summary.payload.locked_count, summary.payload.pending_count) == (2, 0)

    result = await reset_password(env, 1, server_id)
    assert result.success
    assert "安全锁定已解除" in result.message
    assert new_password(result) == media.user(first)["password"]
    assert not media.is_disabled(first)
    assert media.is_disabled(second)
    assert not (await env.get_account(1, server_id)).is_security_locked

    await env.lock_all()
    notified = [n.user_id for n in env.notified("SecurityLockedPayload")]
    assert (notified.count(1), notified.count(2)) == (2, 1)


type Operation = Callable[[AppEnv, int], Awaitable[Any]]


def account_op(method: str, *args: Any, **kwargs: Any) -> Operation:
    """返回对用户 1 执行账号操作的函数。"""

    async def run(env: AppEnv, server_id: int) -> Any:
        return await env.account_call(method, 1, server_id, *args, **kwargs)

    return run


def server_op(method: str) -> Operation:
    async def run(env: AppEnv, server_id: int) -> Any:
        return await env.account_call(method, server_id)

    return run


def global_op(method: str) -> Operation:
    async def run(env: AppEnv, _server_id: int) -> Any:
        return await env.account_call(method)

    return run


async def apply_default_policy(env: AppEnv, server_id: int) -> Any:
    policy = {"enabled": True, "policy": {}, "EnableRemoteAccess": True}
    async with async_session() as session:
        server = await session.get_one(ServerInstance, server_id)
        server.default_user_policy = json.dumps(policy)
        await session.commit()
    return await env.account_call("sync_server_default_user_policy", server_id)


async def revoke_nsfw(env: AppEnv, server_id: int) -> Any:
    async with async_session() as session:
        (await session.get_one(ServerInstance, server_id)).nsfw_enabled = False
        await session.commit()
    return await env.account_call("revoke_server_nsfw", server_id)


async def reward_extend(env: AppEnv, _server_id: int) -> Any:
    async with async_session() as session:
        service = CommunityRewardService(env.app, session)
        eligibility = await service.collect_eligibility(1)
        return await service.grant_extend(eligibility, extend_days=5)


async def reward_traffic(env: AppEnv, _server_id: int) -> Any:
    async with async_session() as session:
        service = CommunityRewardService(env.app, session)
        eligibility = await service.collect_eligibility(1)
        return await service.grant_traffic_pack(eligibility, traffic_pack_ratio=1.0)


NOW = utc_now()
BANNED = {
    "expires_at": NOW - timedelta(days=1),
    "is_banned": True,
    "delete_at": NOW + timedelta(days=5),
}
SUSPENDED = {"is_traffic_suspended": True, "cycle_traffic_bytes": 12 * GIB}
RESET_DUE = SUSPENDED | {"next_reset_at": NOW - timedelta(minutes=1)}
BACK_UNDER_QUOTA = SUSPENDED | {"cycle_traffic_bytes": 1}
EXPIRED_AUTO_RENEW = {"expires_at": NOW - timedelta(minutes=1), "auto_renew": True}

# 名称: (账号初始状态, 操作, 是否会改写媒体服务器策略)
UNLOCK_ATTEMPTS: dict[str, tuple[dict[str, Any], Operation, bool]] = {
    "积分续期": ({}, account_op("renew", True), False),
    "封禁后积分续期": (BANNED, account_op("renew", True), False),
    "封禁后续期码": (BANNED, account_op("renew", False), False),
    "自动续期": (EXPIRED_AUTO_RENEW, account_op("try_auto_renew_account"), False),
    "流量包": (SUSPENDED, account_op("redeem_traffic_pack", 1), False),
    "调整流量": (
        SUSPENDED,
        account_op("adjust_account_cycle_traffic", delta_gib=20),
        False,
    ),
    "周期重置": (RESET_DUE, account_op("reset_account_traffic_cycle"), False),
    "批量解除超流": (
        BACK_UNDER_QUOTA,
        server_op("release_traffic_suspensions"),
        False,
    ),
    "重试解除超流": (
        BACK_UNDER_QUOTA,
        account_op("release_account_traffic_suspension"),
        False,
    ),
    "补做周期重置": (RESET_DUE, global_op("reconcile_missed_traffic_resets"), False),
    "启动校准": (RESET_DUE, global_op("calibrate_account_lifecycles"), False),
    "切换成人内容": ({}, account_op("toggle_nsfw_policy"), True),
    "关闭成人内容": ({}, revoke_nsfw, True),
    "同步默认权限": ({}, apply_default_policy, True),
    "抽奖续期": (BANNED, reward_extend, False),
    "抽奖流量包": (SUSPENDED, reward_traffic, False),
}


@pytest.mark.parametrize("kind", MEDIA_KINDS)
@pytest.mark.parametrize("attempt", UNLOCK_ATTEMPTS)
async def test_only_password_reset_unlocks(env: AppEnv, kind: str, attempt: str):
    state, operation, writes_policy = UNLOCK_ATTEMPTS[attempt]
    server_id, media = await env.add_media_server(
        kind,
        enable_traffic=True,
        enable_traffic_auto_suspend=True,
        traffic_quota_bytes=10 * GIB,
        allow_traffic_pack=True,
        nsfw_library_ids=NSFW_LIBRARY,
        nsfw_enabled=True,
    )
    media_id = media.add_user("a", disabled=bool(state) and "auto_renew" not in state)
    await env.add_account(1, server_id, media_id, **state)
    await env.lock_all()
    media.writes.clear()

    result = await operation(env, server_id)

    assert getattr(result, "success", True), result
    assert media.is_disabled(media_id)
    account = await env.get_account(1, server_id)
    assert account.is_security_locked
    if not writes_policy:
        assert not [path for _, path in media.writes if path.endswith("Policy")]
    if "is_banned" in state:
        assert not account.is_banned
    if "is_traffic_suspended" in state:
        assert not account.is_traffic_suspended

    assert (await reset_password(env, 1, server_id)).success
    assert not media.is_disabled(media_id)


@pytest.mark.parametrize(
    ("state", "reason"),
    [(BANNED, "过期封禁"), ({"is_traffic_suspended": True}, "超流停用")],
)
async def test_reset_keeps_other_restrictions(
    env: AppEnv, state: dict[str, Any], reason: str
):
    server_id, media = await env.add_media_server("emby")
    media_id = media.add_user("a", disabled=True)
    await env.add_account(1, server_id, media_id, **state)
    await env.lock_all()

    result = await reset_password(env, 1, server_id)

    assert result.success
    assert reason in result.message
    assert media.is_disabled(media_id)
    assert not (await env.get_account(1, server_id)).is_security_locked


async def test_reset_without_lock_only_changes_password(env: AppEnv):
    server_id, media = await env.add_media_server("jellyfin")
    media_id = media.add_user("a")
    await env.add_account(1, server_id, media_id)

    result = await reset_password(env, 1, server_id)

    assert new_password(result) == media.user(media_id)["password"]
    assert "锁定" not in result.message
    assert not [path for _, path in media.writes if path.endswith("Policy")]


async def test_offline_servers_are_retried(env: AppEnv):
    online, emby = await env.add_media_server("emby")
    offline, jellyfin = await env.add_media_server("jellyfin")
    locked, unreachable = emby.add_user("a"), jellyfin.add_user("b")
    rejected = emby.add_user("c")
    await env.add_account(1, online, locked)
    await env.add_account(2, offline, unreachable)
    await env.add_account(3, online, rejected)
    await env.add_account(4, online, "deleted-upstream")
    jellyfin.down = True
    emby.failing_users.add(rejected)

    await env.lock_all()

    (summary,) = env.notified("SecurityLockSummaryPayload")
    assert (summary.payload.locked_count, summary.payload.pending_count) == (2, 2)
    assert len(summary.payload.unchecked_servers) == 1
    assert (await env.get_account(2, offline)).security_lock_pending
    assert await enforce_pending_security_locks(env.app) == (0, 2)

    jellyfin.down = False
    emby.failing_users.clear()
    assert await enforce_pending_security_locks(env.app) == (2, 0)
    assert jellyfin.is_disabled(unreachable)
    assert emby.is_disabled(rejected)
    assert await enforce_pending_security_locks(env.app) == (0, 0)
    assert len(env.notified("SecurityLockedPayload")) == 4


async def test_disabled_server_is_locked_after_reenabling(env: AppEnv):
    server_id, media = await env.add_media_server("emby")
    media_id = media.add_user("a")
    await env.add_account(1, server_id, media_id)
    client = env.app.state.media_clients.pop(server_id)
    await env.lock_all()
    assert media.can_login(media_id)

    env.app.state.media_clients[server_id] = client
    await enforce_pending_security_locks(env.app)
    assert not media.can_login(media_id)


async def test_reset_cancels_pending_lock(env: AppEnv):
    server_id, media = await env.add_media_server("emby")
    media_id = media.add_user("a")
    await env.add_account(1, server_id, media_id)
    media.fail_policy = True
    await env.lock_all()
    assert (await env.get_account(1, server_id)).security_lock_pending

    media.fail_policy = False
    assert (await reset_password(env, 1, server_id)).success
    assert await enforce_pending_security_locks(env.app) == (0, 0)
    assert not media.is_disabled(media_id)


async def test_account_stays_locked_when_enabling_fails(env: AppEnv):
    server_id, media = await env.add_media_server("emby")
    media_id = media.add_user("a")
    await env.add_account(1, server_id, media_id)
    await env.lock_all()

    media.fail_policy = True
    assert not (await reset_password(env, 1, server_id)).success
    assert (await env.get_account(1, server_id)).is_security_locked

    media.fail_policy = False
    assert (await reset_password(env, 1, server_id)).success
    assert not media.is_disabled(media_id)


@pytest.mark.parametrize("locked_before", [True, False])
async def test_concurrent_lock_and_reset_stay_consistent(
    env: AppEnv, locked_before: bool
):
    """数据库中的锁定状态必须始终与媒体服务器一致。"""
    server_id, media = await env.add_media_server("emby")
    media.delay = 0.002
    media_ids = [media.add_user(f"u{i}") for i in range(12)]
    for user_id, media_id in enumerate(media_ids, start=1):
        await env.add_account(user_id, server_id, media_id)
    if locked_before:
        await env.lock_all()

    await asyncio.gather(
        env.lock_all(),
        *(reset_password(env, user_id, server_id) for user_id in range(1, 13, 2)),
        enforce_pending_security_locks(env.app),
    )
    await env.settle()
    await enforce_pending_security_locks(env.app)

    for user_id, media_id in enumerate(media_ids, start=1):
        account = await env.get_account(user_id, server_id)
        assert not account.security_lock_pending
        assert media.is_disabled(media_id) == account.is_security_locked


async def test_lock_limits_concurrent_requests(env: AppEnv):
    server_id, media = await env.add_media_server("emby")
    media.delay = 0.002
    media_ids = [media.add_user(f"u{i}") for i in range(100)]
    for user_id, media_id in enumerate(media_ids, start=1):
        await env.add_account(user_id, server_id, media_id)

    await env.lock_all()

    assert not any(media.can_login(media_id) for media_id in media_ids)
    assert media.peak_requests <= 8


async def test_unmanaged_accounts_are_reported(env: AppEnv):
    """没有绑定 Telegram 的账号不会停用，但必须列给管理员。"""
    server_id, media = await env.add_media_server("jellyfin")
    media.add_user("root", admin=True)
    media.add_user("already-off", disabled=True)
    media.add_user("legacy")
    await env.add_account(1, server_id, media.add_user("m").replace("-", ""))

    await env.lock_all()

    (summary,) = env.notified("SecurityLockSummaryPayload")
    names = [item.split(" / ")[1] for item in summary.payload.unmanaged_accounts]
    assert names == ["root（服务器管理员）", "legacy"]


async def test_lock_without_accounts(env: AppEnv):
    result = await env.lock_all()
    assert result.success
    assert "没有媒体账号" in result.message

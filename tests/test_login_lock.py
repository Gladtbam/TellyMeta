"""多次输错密码被媒体服务器锁定后，用户可以自行重置密码解除。"""

from typing import Any

import httpx2
import pytest

from services.security_lock_service import enforce_pending_security_locks
from tests.support import MEDIA_KINDS, AppEnv, FakeMediaServer, login
from tests.test_account_moderation import ME
from tests.test_security_lock import BANNED, SUSPENDED, new_password, reset_password


async def add_member(
    env: AppEnv, kind: Any, **fields: Any
) -> tuple[int, FakeMediaServer, str]:
    server_id, media = await env.add_media_server(kind)
    media_id = media.add_user("me")
    await env.add_account(ME, server_id, media_id, **fields)
    return server_id, media, media_id


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_reset_lifts_login_lock(env: AppEnv, kind: str, bound: bool):
    server_id, media, media_id = await add_member(env, kind, is_admin_bound=bound)
    media.fail_logins(media_id)
    assert media.is_locked_out(media_id)

    result = await reset_password(env, ME, server_id)

    assert result.success and "登录锁定已解除" in result.message
    assert new_password(result) == media.user(media_id)["password"]
    assert not media.is_locked_out(media_id)
    # 不清除失败次数的话，再输错一次就会重新锁定
    media.fail_logins(media_id, 1)
    assert not media.is_locked_out(media_id)


@pytest.mark.parametrize(
    ("kind", "policy"),
    [
        ("jellyfin", {"InvalidLoginAttemptCount": 2, "LoginAttemptsBeforeLockout": 3}),
        (
            "jellyfin",
            {"InvalidLoginAttemptCount": 20, "LoginAttemptsBeforeLockout": -1},
        ),
        ("jellyfin", {}),
        ("emby", {"InvalidLoginAttemptCount": 10, "LockedOutDate": 1_700_000_000}),
        ("emby", {}),
    ],
)
async def test_reset_keeps_manually_disabled_account(
    env: AppEnv, kind: str, policy: dict[str, Any]
):
    """在媒体服务器后台停用的账号，不能靠重置密码恢复。"""
    server_id, media, media_id = await add_member(env, kind)
    media.user(media_id)["Policy"] |= {"IsDisabled": True, **policy}

    result = await reset_password(env, ME, server_id)

    assert result.success and "请联系管理员" in result.message
    assert "已解除" not in result.message
    assert media.is_disabled(media_id)


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (BANNED, "过期封禁"),
        (SUSPENDED, "超流停用"),
        ({"is_admin_suspended": True}, "管理员停用"),
    ],
)
@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_reset_keeps_other_restrictions(
    env: AppEnv, kind: str, state: dict[str, Any], reason: str
):
    server_id, media, media_id = await add_member(env, kind, **state)
    media.fail_logins(media_id)
    media.user(media_id)["Policy"]["IsDisabled"] = True

    result = await reset_password(env, ME, server_id)

    assert result.success and reason in result.message
    assert "已解除" not in result.message
    assert media.is_disabled(media_id)


async def test_failed_unlock_can_be_retried(env: AppEnv):
    server_id, media, media_id = await add_member(env, "jellyfin")
    media.fail_logins(media_id)
    media.fail_policy = True

    result = await reset_password(env, ME, server_id)
    assert not result.success and "登录锁定" in result.message

    media.fail_policy = False
    assert (await reset_password(env, ME, server_id)).success
    assert not media.is_locked_out(media_id)


async def test_temporary_lock_does_not_hide_new_password(env: AppEnv):
    """Emby 会自行解除锁定，提前解除失败时新密码仍然有效，必须告诉用户。"""
    server_id, media, media_id = await add_member(env, "emby")
    media.fail_logins(media_id)
    media.fail_policy = True

    result = await reset_password(env, ME, server_id)

    assert result.success and "等几分钟" in result.message
    assert new_password(result) == media.user(media_id)["password"]


async def test_pending_security_lock_is_cleared_despite_failure(env: AppEnv):
    """安全锁定尚未写入服务器时，提前解除 Emby 临时锁定失败，也不能在重置密码后又被停用。"""
    server_id, media, media_id = await add_member(env, "emby")
    media.fail_logins(media_id)
    media.fail_policy = True
    await env.lock_all()
    assert (await reset_password(env, ME, server_id)).success

    media.fail_policy = False
    assert await enforce_pending_security_locks(env.app) == (0, 0)
    assert not media.is_disabled(media_id)


# ---------- 小程序 ----------


async def test_member_sees_and_lifts_own_lock(
    live_env: AppEnv, api: httpx2.AsyncClient
):
    server_id, media, media_id = await add_member(live_env, "jellyfin")
    other = media.add_user("other")
    await live_env.add_account(8, server_id, other)
    media.fail_logins(media_id)

    async def blocks(user_id: int = ME) -> Any:
        response = await api.get("/api/miniapp/server_blocks", headers=login(user_id))
        assert response.status_code == 200, response.text
        return response.json()

    assert await blocks() == [{"server_id": server_id, "reason": "login_locked"}]
    assert await blocks(8) == []

    reset = f"/api/miniapp/accounts/{server_id}/reset_password"
    assert (await api.post(reset, headers=login(8))).json()["success"]
    assert media.is_locked_out(media_id)
    assert (await api.post(reset, headers=login(ME))).json()["success"]
    assert not media.is_locked_out(media_id)
    assert await blocks() == []

    media.user(media_id)["Policy"]["IsDisabled"] = True
    assert await blocks() == [{"server_id": server_id, "reason": "disabled"}]
    await live_env.update_account(ME, server_id, is_admin_suspended=True)
    assert await blocks() == []
    await live_env.update_account(ME, server_id, is_admin_suspended=False)
    media.down = True
    assert await blocks() == []

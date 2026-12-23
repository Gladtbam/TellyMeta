"""停机、服务器停用或离线之后，账号状态能正确恢复。"""

from datetime import timedelta

import pytest

from core.database import async_session
from core.scheduler_jobs import (
    delete_expired_banned_users,
    retry_pending_nsfw_revokes,
)
from core.time_utils import utc_now
from repositories.config_repo import ConfigRepository
from tests.support import MEDIA_KINDS, NSFW_LIBRARY, AppEnv, FakeMediaServer

ME = 9


@pytest.fixture
async def account(env: AppEnv) -> tuple[int, FakeMediaServer, str]:
    server_id, media = await env.add_media_server("emby")
    media_id = media.add_user("u9")
    await env.add_account(ME, server_id, media_id)
    return server_id, media, media_id


@pytest.mark.parametrize("is_banned", [False, True])
async def test_account_gets_full_grace_after_outage(
    env: AppEnv, account: tuple[int, FakeMediaServer, str], is_banned: bool
):
    """停机超过宽限期时，恢复后不能立即删除账号：成员在此期间无法续期。"""
    server_id, media, media_id = account
    now = utc_now()
    fields = {"is_banned": True, "delete_at": now - timedelta(days=3)}
    await env.update_account(
        ME,
        server_id,
        expires_at=now - timedelta(days=10),
        grace_delete_reminder_sent=is_banned,
        **(fields if is_banned else {}),
    )

    await env.account_call("calibrate_account_lifecycles")

    saved = await env.get_account(ME, server_id)
    assert saved.is_banned
    assert saved.delete_at is not None
    assert timedelta(days=6.9) < saved.delete_at - now < timedelta(days=7.1)
    assert not saved.grace_delete_reminder_sent, "删除前要重新提醒"
    assert media.has_user(media_id)
    assert env.scheduler.jobs[f"grace_delete_{ME}_{server_id}"] == saved.delete_at


async def test_account_is_deleted_on_time(
    env: AppEnv, account: tuple[int, FakeMediaServer, str]
):
    server_id, media, media_id = account
    await env.update_account(
        ME, server_id, is_banned=True, delete_at=utc_now() - timedelta(minutes=5)
    )
    result = await env.account_call("delete_expired_banned_account", ME, server_id)
    assert result == "deleted"
    assert not media.has_user(media_id)


@pytest.mark.parametrize("outage", ["disabled", "offline"])
async def test_grace_restarts_only_when_server_is_back(
    env: AppEnv,
    account: tuple[int, FakeMediaServer, str],
    monkeypatch: pytest.MonkeyPatch,
    outage: str,
):
    """服务器停用或离线期间，每日巡检不能反复顺延删除时间，否则恢复时剩余的时间长短不定。"""
    monkeypatch.setattr("main.app", env.app)
    server_id, media, media_id = account
    missed = utc_now() - timedelta(days=3)
    await env.update_account(ME, server_id, is_banned=True, delete_at=missed)
    clients = env.app.state.media_clients
    client = clients[server_id]
    if outage == "disabled":
        del clients[server_id]
    media.down = True

    await delete_expired_banned_users()

    assert (await env.get_account(ME, server_id)).delete_at == missed
    assert f"grace_delete_{ME}_{server_id}" not in env.scheduler.jobs

    clients[server_id], media.down = client, False
    await delete_expired_banned_users()
    delete_at = (await env.get_account(ME, server_id)).delete_at
    assert delete_at is not None and delete_at > utc_now() + timedelta(days=6.9)
    assert media.has_user(media_id)


async def test_zero_grace_still_deletes_after_outage(
    env: AppEnv, account: tuple[int, FakeMediaServer, str]
):
    server_id, media, media_id = account
    async with async_session() as session:
        await ConfigRepository(session).set_settings(
            ConfigRepository.KEY_ACCOUNT_DELETE_GRACE_DAYS, "0"
        )
    missed = utc_now() - timedelta(days=5)
    await env.update_account(
        ME, server_id, is_banned=True, expires_at=missed, delete_at=missed
    )
    for _ in range(2):
        await env.account_call("delete_expired_banned_account", ME, server_id)
    assert not media.has_user(media_id)


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_nsfw_switch_keeps_account_disabled_by_media_admin(
    env: AppEnv, kind: str
):
    server_id, media = await env.add_media_server(
        kind, nsfw_enabled=True, nsfw_library_ids=NSFW_LIBRARY
    )
    media_id = media.add_user("u9", disabled=True)
    await env.add_account(ME, server_id, media_id)
    assert (await env.account_call("toggle_nsfw_policy", ME, server_id)).success
    assert media.is_disabled(media_id)


async def test_unfinished_nsfw_revocation_survives_restart(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    server_id, media = await env.add_media_server(
        "emby", nsfw_enabled=False, nsfw_library_ids=NSFW_LIBRARY
    )
    media_id = media.add_user("u9")
    await env.add_account(ME, server_id, media_id)
    media.down = True
    assert await env.account_call("revoke_server_nsfw", server_id) == (0, 1)

    # 重启后内存状态清空，只剩数据库中的配置
    del env.app.state._pending_nsfw_revokes
    media.down = False
    monkeypatch.setattr("main.app", env.app)
    await retry_pending_nsfw_revokes()

    assert not media.user(media_id)["Policy"]["EnableAllFolders"]
    saved = ConfigRepository.cache[ConfigRepository.KEY_PENDING_NSFW_REVOKES]
    assert saved == "{}"

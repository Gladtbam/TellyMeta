"""Bot 管理员：群组创建者的权限与群组转让。"""

from types import SimpleNamespace

import httpx2
import pytest
from telethon.errors import ChatAdminRequiredError
from telethon.tl.types import (
    ChannelParticipantAdmin,
    ChannelParticipantCreator,
    ChatAdminRights,
    User,
)

from bootstrap.initialization import initialize_admin
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from repositories.telegram_repo import TelegramRepository
from tests.support import AppEnv, login

OLD_OWNER, NEW_OWNER = 1, 5


async def start(env: AppEnv) -> tuple[set[int], int | None]:
    """模拟程序启动，返回管理员与群组创建者。"""
    async with async_session() as session:
        result = await initialize_admin(session, env.telegram)  # type: ignore[arg-type]
        assert result[0] == set(await TelegramRepository(session).get_admins())
    env.app.state.admin_ids, env.app.state.creator_id = result
    return result


async def list_admins(api: httpx2.AsyncClient, user_id: int) -> dict[int, dict]:
    response = await api.get("/api/settings/admins", headers=login(user_id))
    assert response.status_code == 200, response.text
    return {admin["id"]: admin for admin in response.json()}


async def test_new_owner_gets_access_after_transfer(
    live_env: AppEnv, api: httpx2.AsyncClient
):
    live_env.telegram.creator_id = OLD_OWNER
    assert await start(live_env) == ({OLD_OWNER}, OLD_OWNER)
    toggle_old = f"/api/settings/admins/{OLD_OWNER}/toggle"
    refused = await api.post(toggle_old, headers=login(OLD_OWNER))
    assert refused.status_code == 400
    assert "创建者" in refused.json()["detail"]

    # 转让后原创建者退群，不再出现在群管理员中
    live_env.telegram.creator_id = NEW_OWNER
    assert await start(live_env) == ({OLD_OWNER, NEW_OWNER}, NEW_OWNER)
    admins = await list_admins(api, NEW_OWNER)
    assert list(admins) == [NEW_OWNER, OLD_OWNER]
    assert admins[NEW_OWNER]["is_creator"] and admins[NEW_OWNER]["is_bot_admin"]
    assert not admins[OLD_OWNER]["is_group_admin"]
    assert admins[OLD_OWNER]["name"] == f"user{OLD_OWNER}"

    response = await api.post(toggle_old, headers=login(NEW_OWNER))
    assert response.status_code == 200, response.text
    response = await api.get("/api/settings/admins", headers=login(OLD_OWNER))
    assert response.status_code == 403
    assert list(await list_admins(api, NEW_OWNER)) == [NEW_OWNER]
    assert await start(live_env) == ({NEW_OWNER}, NEW_OWNER), "撤销后重启不会恢复"


async def test_transfer_while_running(live_env: AppEnv, api: httpx2.AsyncClient):
    """运行期间转让：现有管理员可以直接为新创建者开启权限。"""
    live_env.telegram.creator_id = OLD_OWNER
    await start(live_env)
    live_env.telegram.creator_id = NEW_OWNER
    live_env.telegram.group_admins = [OLD_OWNER]
    admins = await list_admins(api, OLD_OWNER)
    assert admins[NEW_OWNER]["is_creator"] and not admins[NEW_OWNER]["is_bot_admin"]
    for user_id in (NEW_OWNER, OLD_OWNER):
        url = f"/api/settings/admins/{user_id}/toggle"
        response = await api.post(url, headers=login(OLD_OWNER))
        assert response.status_code == 200, response.text
    assert live_env.app.state.admin_ids == {NEW_OWNER}


async def test_revoke_after_user_record_was_deleted(
    live_env: AppEnv, api: httpx2.AsyncClient
):
    """管理员的用户记录被 /del 清除后，仍可以在页面上撤销其权限。"""
    live_env.telegram.creator_id = OLD_OWNER
    await live_env.add_user(2, is_admin=True)
    await start(live_env)
    async with async_session() as session:
        await TelegramRepository(session).delete_by_id(2)
    response = await api.post("/api/settings/admins/2/toggle", headers=login(OLD_OWNER))
    assert response.status_code == 200, response.text
    assert live_env.app.state.admin_ids == {OLD_OWNER}


async def test_unavailable_owner_keeps_existing_admins(
    live_env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    await live_env.add_user(2, is_admin=True)

    async def fail() -> None:
        raise ChatAdminRequiredError(None)

    monkeypatch.setattr(live_env.telegram, "get_chat_admins", fail)
    assert await start(live_env) == ({2}, None)


async def test_reading_group_admins(monkeypatch: pytest.MonkeyPatch):
    def member(user_id: int, participant: object, *, bot: bool = False) -> User:
        user = User(user_id, bot=bot)
        vars(user)["participant"] = participant  # Telethon 在查询成员时附加
        return user

    rights = ChatAdminRights()
    members = [
        member(3, ChannelParticipantAdmin(3, 1, None, rights)),
        member(4, ChannelParticipantAdmin(4, 1, None, rights), bot=True),
        member(1, ChannelParticipantCreator(1, rights)),
    ]

    async def participants(_chat_id: int, **_: object):
        for item in members:
            yield item

    async def online() -> None: ...

    client = TelethonClientWarper.__new__(TelethonClientWarper)
    client.client = SimpleNamespace(iter_participants=participants)  # type: ignore[assignment]
    client.chat_id = -1001  # type: ignore[assignment]
    monkeypatch.setattr(client, "_wait_until_online", online)
    admins = await client.get_chat_admins()
    assert [(user.id, is_creator) for user, is_creator in admins] == [
        (1, True),
        (3, False),
    ]

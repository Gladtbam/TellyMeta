"""媒体账号的用户名：注册与兑换注册码时自己填写，之后可以修改。"""

import asyncio
import re
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from sqlalchemy import select

from core.database import async_session
from models.orm import ActiveCode, ScoreRecord, ServerInstance, TelegramUser
from repositories.code_repo import CodeRepository
from services.accounts import registration
from services.accounts.media_name import normalize_media_name
from tests.support import MEDIA_KINDS, AppEnv, FakeMediaServer, login

ME, OTHER = 9, 10


async def post(api: httpx2.AsyncClient, path: str, user_id: int = ME, **kw: Any) -> Any:
    response = await api.post(f"/api/miniapp{path}", headers=login(user_id), **kw)
    assert response.status_code == 200, response.text
    return response.json()


async def add_member(
    env: AppEnv, server: tuple[int, FakeMediaServer], user_id: int = ME, **fields: Any
) -> str:
    """登记一个已有媒体账号的成员，返回媒体侧 ID；用户名为 ``u<ID>``。"""
    server_id, media = server
    media_id = media.add_user(f"u{user_id}", admin=fields.get("is_admin_bound", False))
    await env.add_account(user_id, server_id, media_id, **fields)
    return media_id


async def create_code(server_id: int, code_type: str) -> str:
    async with async_session() as session:
        return (await CodeRepository(session).create(code_type, None, server_id)).code


async def is_unused(code: str) -> bool:
    async with async_session() as session:
        stmt = select(ActiveCode.used_at).where(ActiveCode.code == code)
        return (await session.execute(stmt)).scalar_one() is None


# --- 填写规则 ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("bob", "bob"),
        ("  Bob_the-2nd-user ", "Bob_the-2nd-user"),
        ("追剧的小明", "追剧的小明"),
        ("ＡＢＣ１２", "ABC12"),
        ("éclair", "éclair"),
        ("e\u0301clair", "éclair"),
        ("a" * 32, "a" * 32),
    ],
)
def test_accepted_names(raw: str, expected: str):
    name = normalize_media_name(raw)
    assert name == expected
    # Jellyfin 10.9 起各版本用户名规则的交集，Emby 与其同源
    assert re.fullmatch(r"(?!\s)[\w\ \-'._@]+(?<!\s)", name)


@pytest.mark.parametrize(
    "raw",
    [
        "", "a", "a" * 33, "a b", "a\u3000b", "a\tb", ".bob", "bob.", "b.ob", "b．ob", "-bob", "bob_",
        "..", "a/b", "a\\b", "a@b", "a'b", "a+b", "a:b", "<b>bob</b>", "a`b", "小明🎬",
        "bob\u200b", "bo\u202eb", "a\x00b", "½½", "፩፪",
    ],
)  # fmt: skip
def test_rejected_names(raw: str):
    with pytest.raises(ValueError, match="用户名"):
        normalize_media_name(raw)


# --- 注册与兑换 ---


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_signup_uses_the_chosen_name(
    env: AppEnv, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch, kind: str
):
    """没有设置 Telegram 用户名也能注册，账号使用自己填写的名字。"""

    async def no_username(_user_id: int, need_username: bool = False) -> Any:
        return False if need_username else "昵称"

    monkeypatch.setattr(env.telegram, "get_user_name", no_username)
    server_id, media = await env.add_media_server(kind, registration_mode="open")
    await env.add_user(ME)

    missing = await post(api, f"/signup/{server_id}")
    assert not missing["success"] and "请填写用户名" in missing["message"]
    invalid = await post(api, f"/signup/{server_id}", params={"media_name": "a b"})
    assert not invalid["success"] and "空格" in invalid["message"]
    assert not media.users

    params = {"media_name": " 追剧的小明 "}
    assert (await post(api, f"/signup/{server_id}", params=params))["success"]
    (user,) = media.users.values()
    assert user["Name"] == "追剧的小明"
    assert (await env.get_account(ME, server_id)).media_name == "追剧的小明"
    (message,) = [kw for name, _, kw in env.telegram.calls if name == "send_message"]
    assert "用户名: `追剧的小明`" in str(message)


async def test_taken_name_costs_nothing(env: AppEnv):
    """重名时积分与名额都没有动过，积分明细中也不会留下扣除与退回。"""
    paid, first = await env.add_media_server("emby", registration_mode="default")
    limited, second = await env.add_media_server(
        "jellyfin", registration_mode="count", registration_count_limit=1
    )
    first.add_user("Bob")
    second.add_user("Bob")
    await env.add_user(ME, score=10**6)

    for server_id in (paid, limited):
        result = await env.account_call("register", ME, "bob", server_id)
        assert result.message == "用户名 bob 已被使用，请换一个。"

    async with async_session() as session:
        user = await session.get(TelegramUser, ME)
        server = await session.get(ServerInstance, limited)
        assert user is not None and user.score == 10**6
        assert server is not None and server.registration_count_limit == 1
        assert not (await session.execute(select(ScoreRecord))).scalars().all()


async def test_closed_server_does_not_reveal_names(env: AppEnv):
    """未开放注册时直接拒绝，不能借此试出哪些用户名存在。"""
    server_id, media = await env.add_media_server("emby", registration_mode="close")
    media.add_user("Bob")
    await env.add_user(ME)
    for name in ("bob", "nobody"):
        result = await env.account_call("register", ME, name, server_id)
        assert result.message == "该服务器当前未开放注册。"


async def test_unreachable_server_costs_nothing(env: AppEnv):
    server_id, media = await env.add_media_server("emby", registration_mode="default")
    await env.add_user(ME, score=10**6)
    media.down = True
    result = await env.account_call("register", ME, "bob", server_id)
    assert not result.success and "无法连接" in result.message
    async with async_session() as session:
        assert not (await session.execute(select(ScoreRecord))).scalars().all()


async def test_signup_code_asks_for_a_name_first(env: AppEnv, api: httpx2.AsyncClient):
    """没有填写用户名或重名时注册码不会被用掉，填写后可以继续使用。"""
    server_id, media = await env.add_media_server("emby", name="影院")
    media.add_user("Bob")
    await env.add_user(ME)
    code = await create_code(server_id, "signup")

    asked = await post(api, "/redeem_code", params={"code": code})
    assert (asked["success"], asked["needs_media_name"]) == (False, True)
    assert "「影院」（Emby）的注册码" in asked["message"]
    assert await is_unused(code)

    taken = await post(api, "/redeem_code", params={"code": code, "media_name": "bob"})
    assert (taken["success"], taken["needs_media_name"]) == (False, False)
    assert "已被使用" in taken["message"]
    assert await is_unused(code)

    done = await post(api, "/redeem_code", params={"code": code, "media_name": "nine"})
    assert done["success"]
    assert not await is_unused(code)
    assert (await env.get_account(ME, server_id)).media_name == "nine"


async def test_code_is_not_worth_a_name_when_already_registered(
    env: AppEnv, api: httpx2.AsyncClient
):
    server = await env.add_media_server("emby")
    await add_member(env, server)
    code = await create_code(server[0], "signup")
    result = await post(api, "/redeem_code", params={"code": code})
    assert not result["needs_media_name"] and "已经在" in result["message"]


async def test_renew_code_needs_no_name(env: AppEnv, api: httpx2.AsyncClient):
    server = await env.add_media_server("emby")
    await add_member(env, server)
    before = (await env.get_account(ME, server[0])).expires_at
    code = await create_code(server[0], "renew")
    assert (await post(api, "/redeem_code", params={"code": code}))["success"]
    account = await env.get_account(ME, server[0])
    assert account.expires_at > before and account.media_name == "u9"


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_two_people_want_the_same_name(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch, kind: str
):
    """后一个人的创建请求没有响应时，清理不能删掉前一个人刚建好的账号。"""
    monkeypatch.setattr(registration, "_CREATED_LOOKUP_INTERVAL_SECONDS", 0)
    server_id, media = await env.add_media_server(kind, registration_mode="open")
    media.delay = 0.01
    await env.add_user(ME, OTHER)
    client = env.app.state.media_clients[server_id]
    original, calls = client.create, []

    async def create(name: str) -> Any:
        calls.append(name)
        if len(calls) > 1:
            raise httpx2.ReadTimeout("no reply")
        return await original(name)

    monkeypatch.setattr(client, "create", create)
    results = await asyncio.gather(
        env.account_call("register", ME, "bob", server_id),
        env.account_call("register", OTHER, "BOB", server_id),
    )
    assert [result.success for result in results] == [True, False]
    assert "已被使用" in results[1].message
    account = await env.get_account(ME, server_id)
    assert media.has_user(account.media_id)


async def test_late_rename_is_not_mistaken_for_a_failed_signup(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    """别人的改名在检查用户名之后才生效，此时创建又没有响应，不能删掉那个人的账号。"""
    server = server_id, media = await env.add_media_server(
        "emby", registration_mode="open"
    )
    media_id = await add_member(env, server, OTHER)
    await env.add_user(ME)

    async def create(name: str) -> Any:
        media.user(media_id)["Name"] = name
        raise httpx2.ReadError("no reply")

    monkeypatch.setattr(env.app.state.media_clients[server_id], "create", create)
    assert not (await env.account_call("register", ME, "bob", server_id)).success
    assert media.can_login(media_id)


# --- 改名 ---


@pytest.mark.parametrize("kind", MEDIA_KINDS)
@pytest.mark.parametrize("bound", [False, True])
async def test_rename_keeps_everything_else(
    env: AppEnv, api: httpx2.AsyncClient, kind: str, bound: bool
):
    server = server_id, media = await env.add_media_server(kind)
    media_id = await add_member(env, server, is_admin_bound=bound)
    before = dict(media.user(media_id))

    result = await post(
        api, f"/accounts/{server_id}/rename", json={"media_name": "小明"}
    )

    assert result["success"], result["message"]
    assert "小明" in result["message"] and "密码不变" in result["message"]
    assert media.user(media_id) == {**before, "Name": "小明"}
    assert (await env.get_account(ME, server_id)).media_name == "小明"


async def test_rename_is_limited_to_own_account(env: AppEnv, api: httpx2.AsyncClient):
    server = server_id, media = await env.add_media_server("emby")
    media_id = await add_member(env, server, OTHER)
    await env.add_user(ME)
    response = await api.post(
        f"/api/miniapp/accounts/{server_id}/rename",
        headers=login(ME),
        json={"media_name": "小明"},
    )
    assert response.status_code in (403, 404)
    assert media.user(media_id)["Name"] == "u10"


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_rename_rejects_bad_names(env: AppEnv, kind: str):
    server = server_id, media = await env.add_media_server(kind)
    media_id = await add_member(env, server)
    media.add_user("Bob")

    async def rename(name: str) -> tuple[bool, str]:
        result = await env.account_call("rename_account", ME, server_id, name)
        return result.success, result.message

    media.writes.clear()
    assert await rename("bob") == (False, "用户名 bob 已被使用，请换一个。")
    assert await rename("u9") == (False, "新用户名和现在的一样。")
    assert (await rename("a b"))[0] is False
    assert not media.writes
    # 只改大小写不算重名
    assert (await rename("U9"))[0] is True
    assert media.user(media_id)["Name"] == "U9"


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_client_submits_the_whole_profile(env: AppEnv, kind: str):
    """资料不完整时服务器会清空用户设置或报错，因此必须整份提交。"""
    server_id, media = await env.add_media_server(kind)
    media_id = media.add_user("u9")
    before = dict(media.user(media_id))
    await env.app.state.media_clients[server_id].rename_user(media_id, "小明")
    assert media.user(media_id) == {**before, "Name": "小明"}


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_rename_without_a_reply(env: AppEnv, kind: str):
    """服务器已经改好但没有响应时，应当作成功并保存新用户名。"""
    server = server_id, media = await env.add_media_server(kind)
    media_id = await add_member(env, server)
    client = env.app.state.media_clients[server_id]
    update = client._update_user

    async def lose_reply(*args: Any) -> None:
        await update(*args)
        raise httpx2.ReadTimeout("no reply")

    client._update_user = lose_reply
    assert (await env.account_call("rename_account", ME, server_id, "小明")).success
    assert media.user(media_id)["Name"] == "小明"
    assert (await env.get_account(ME, server_id)).media_name == "小明"


async def test_failed_rename_changes_nothing(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    server = server_id, media = await env.add_media_server("emby")
    media_id = await add_member(env, server)
    client = env.app.state.media_clients[server_id]
    monkeypatch.setattr(
        client, "_update_user", AsyncMock(side_effect=httpx2.ReadTimeout("no reply"))
    )
    failed = await env.account_call("rename_account", ME, server_id, "小明")
    media.down = True
    offline = await env.account_call("rename_account", ME, server_id, "小明")
    assert "没有成功" in failed.message and "无法连接" in offline.message
    assert media.user(media_id)["Name"] == "u9"
    assert (await env.get_account(ME, server_id)).media_name == "u9"


async def test_name_changed_on_the_media_server(env: AppEnv):
    """在媒体服务器后台改过名时以后台为准，填写后台的名字即可同步到本地。"""
    server = server_id, media = await env.add_media_server("emby")
    media_id = await add_member(env, server)
    media.user(media_id)["Name"] = "backend"
    media.writes.clear()

    synced = await env.account_call("rename_account", ME, server_id, "backend")
    assert synced.success and not media.writes
    assert (await env.get_account(ME, server_id)).media_name == "backend"

    media.user(media_id)["Name"] = "other"
    assert (await env.account_call("rename_account", ME, server_id, "backend")).success
    assert media.user(media_id)["Name"] == "backend"

    del media.users[media_id]
    gone = await env.account_call("rename_account", ME, server_id, "小明")
    assert not gone.success and "找不到" in gone.message

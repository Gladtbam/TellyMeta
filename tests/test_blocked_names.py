"""不能用作媒体账号用户名的名称：注册、使用注册码与改名时都要拦住。"""

import httpx2
import pytest
from sqlalchemy import select

from core.database import async_session
from models.orm import ScoreRecord
from repositories.config_repo import ConfigRepository
from services.accounts.blocked_names import find_blocked_reason, parse_blocked_names
from services.word_lists import MAX_ENTRIES
from tests.support import MEDIA_KINDS, AppEnv, login
from tests.test_media_name import ME, OTHER, add_member, create_code, is_unused, post

ADMIN = 1
URL = "/api/settings/system/usernames"


def configure(names: str = "", words: str = "") -> None:
    ConfigRepository.cache["account:blocked_usernames"] = names
    ConfigRepository.cache["account:blocked_username_words"] = words


# ------------------------------------------------------------------ 判断规则


@pytest.mark.parametrize(
    "name",
    [
        "admin", "Admin", "ADMIN", "admin01", "2admin", "1admin2", "ad_min", "a-d-m-i-n",
        "Admin_01", "ádmin", "аdmіn", "ＡＤＭＩＮ", "root", "Emby", "jellyfin2", "站长", "站_长",
        "管理员", "超级管理员", "官方", "TG官方账号", "官_方", "客服小美", "1客-服2", "管理員",
    ],
)  # fmt: skip
def test_default_list_blocks_impersonation(name: str):
    assert find_blocked_reason(name)


@pytest.mark.parametrize(
    "name",
    [
        "badminton", "admiral", "administer", "robot", "bottle", "rooter", "embyfan",
        "ecosystem", "小明", "系统工程师", "站长之家", "bob", "007", "12_34", "иван", "がく",
        "각", "客家人", "官员", "方官",
    ],
)  # fmt: skip
def test_default_list_keeps_ordinary_names(name: str):
    assert not find_blocked_reason(name)


@pytest.mark.parametrize(
    ("names", "words", "allowed", "blocked"),
    [
        # 名单里的数字要完全一致，不会连带禁止去掉数字后的名字
        ("vip8", "", "vip", "VIP_8"),
        ("vip8", "", "vip88", "vip8"),
        ("007", "", "0070", "0_07"),
        ("админ", "", "иван", "Админ1"),
        ("", "가", "각", "가을"),
        ("", "か", "がく", "かな"),
        ("", "88", "808", "bob88"),
        ("", "", "admin", ""),
        ("\n \n", "\n--\n", "12", ""),
    ],
)
def test_custom_lists(names: str, words: str, allowed: str, blocked: str):
    configure(names, words)
    assert not find_blocked_reason(allowed)
    assert not blocked or find_blocked_reason(blocked)


def test_reason_names_the_entry():
    configure("Root", "官方")
    assert find_blocked_reason("root_1").startswith("「Root」是保留名称")
    assert find_blocked_reason("官_方号") == "用户名不能包含「官方」，请换一个。"


def test_list_can_be_separated_in_any_way():
    raw = "admin, Root，ADMIN\n站长、 客服;  ！！ \n\nad-min"
    assert parse_blocked_names(raw) == ["admin", "Root", "站长", "客服"]


# ------------------------------------------------------------------ 注册与改名


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_signup_is_refused_before_paying(
    env: AppEnv, api: httpx2.AsyncClient, kind: str
):
    server_id, media = await env.add_media_server(kind, registration_mode="default")
    await env.add_user(ME, score=10**6)
    for name in ("admin", "官方小号"):
        result = await post(api, f"/signup/{server_id}", json={"media_name": name})
        assert not result["success"] and "请换一个" in result["message"]
    assert not media.users
    async with async_session() as session:
        assert not (await session.execute(select(ScoreRecord))).scalars().all()

    allowed = await post(api, f"/signup/{server_id}", json={"media_name": "badminton"})
    assert allowed["success"], allowed


async def test_closed_server_is_reported_first(env: AppEnv):
    server_id, _ = await env.add_media_server("emby", registration_mode="close")
    await env.add_user(ME)
    result = await env.account_call("register", ME, "admin", server_id)
    assert "未开放注册" in result.message


async def test_signup_code_is_kept(env: AppEnv, api: httpx2.AsyncClient):
    server_id, media = await env.add_media_server("emby", registration_mode="close")
    await env.add_user(ME)
    code = await create_code(server_id, "signup")
    body = {"code": code, "media_name": "客服"}
    refused = await post(api, "/redeem_code", json=body)
    assert not refused["success"] and "不能包含「客服」" in refused["message"]
    assert await is_unused(code) and not media.users
    assert (await post(api, "/redeem_code", json=body | {"media_name": "小明"}))[
        "success"
    ]


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_rename_is_refused_before_paying(env: AppEnv, kind: str):
    server = await env.add_media_server(
        kind, rename_points_mode="fixed", rename_points_fixed=30
    )
    await env.add_user(ME, score=100)
    media_id = await add_member(env, server)
    server_id, media = server
    result = await env.account_call("rename_account", ME, server_id, "Admin_1")
    assert not result.success and "保留名称" in result.message
    assert media.user(media_id)["Name"] == f"u{ME}"
    async with async_session() as session:
        assert not (await session.execute(select(ScoreRecord))).scalars().all()


async def test_name_set_on_the_media_server_can_still_be_synced(env: AppEnv):
    """服主在媒体服务器后台改成的名字，本人仍可以同步过来。"""
    server = await env.add_media_server("emby")
    await env.add_user(ME)
    media_id = await add_member(env, server)
    server[1].user(media_id)["Name"] = "Support"
    result = await env.account_call("rename_account", ME, server[0], "Support")
    assert result.success, result.message
    assert (await env.get_account(ME, server[0])).media_name == "Support"


async def test_bot_admins_are_not_restricted(env: AppEnv):
    server = await env.add_media_server("emby", registration_mode="open")
    server_id, media = server
    await env.add_user(ADMIN, is_admin=True, score=10**6)
    await env.add_user(OTHER)
    assert (await env.account_call("register", ADMIN, "admin", server_id)).success
    assert (await env.account_call("rename_account", ADMIN, server_id, "官方")).success
    refused = await env.account_call("register", OTHER, "admin", server_id)
    assert not refused.success
    assert [user["Name"] for user in media.users.values()] == ["官方"]


# ------------------------------------------------------------------ 设置


async def test_lists_are_edited_in_the_mini_app(env: AppEnv, api: httpx2.AsyncClient):
    await env.add_user(ADMIN, is_admin=True)
    await env.add_user(ME)
    system = (await api.get("/api/settings/system", headers=login(ADMIN))).json()
    assert "admin" in system["blocked_usernames"].split("\n")
    assert "官方" in system["blocked_username_words"].split("\n")

    form = {"blocked_usernames": "盟主, 盟_主\nVIP", "blocked_username_words": ""}
    assert (await api.post(URL, json=form, headers=login(ME))).status_code == 403
    assert (await api.post(URL, json=form, headers=login(ADMIN))).is_success
    system = (await api.get("/api/settings/system", headers=login(ADMIN))).json()
    assert system["blocked_usernames"] == "盟主\nVIP"
    assert system["blocked_username_words"] == ""
    assert find_blocked_reason("vip1") and not find_blocked_reason("admin")


@pytest.mark.parametrize(
    "raw", ["\n".join(f"名字{i}号" for i in range(MAX_ENTRIES + 1)), "长" * 101]
)
async def test_oversized_lists_are_refused(
    env: AppEnv, api: httpx2.AsyncClient, raw: str
):
    await env.add_user(ADMIN, is_admin=True)
    for field in ("blocked_usernames", "blocked_username_words"):
        form = {"blocked_usernames": "", "blocked_username_words": ""} | {field: raw}
        body = (await api.post(URL, json=form, headers=login(ADMIN))).json()
        assert not body["success"] and "最多" in body["message"]
    assert find_blocked_reason("admin"), "没有保存，仍用原来的名单"

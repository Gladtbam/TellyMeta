"""新成员的欢迎消息与入群后禁言。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from telethon import errors
from telethon.tl.types import (
    ChannelParticipant,
    ChannelParticipantBanned,
    ChatBannedRights,
    PeerUser,
)

from bot.membership import user_join_handler
from core.database import async_session
from core.telegram_manager import is_muted
from core.time_utils import utc_now
from repositories.config_repo import ConfigRepository
from services.group_members import find_member_refusal
from services.join_welcome import JoinWelcome, describe_minutes
from services.verification_service import VerificationService
from tests.support import AppEnv, login
from tests.test_join_requests import GatedGroup, apply, group
from tests.test_verification import (
    ADMIN,
    BOT,
    GROUP,
    MEMBER,
    click,
    join,
    membership,
    open_bot,
)

__all__ = ["group"]

NAME = f"[user9](tg://user?id={MEMBER})"
WELCOME: dict[str, Any] = {
    "join_welcome_enabled": True,
    "join_welcome_text": "你好 {昵称}\n\n{禁言时长}后可以发言\n\n**规则**见置顶",
    "welcome_message_keep_minutes": 30,
    "join_mute_minutes": 0,
}


async def configure(api: httpx2.AsyncClient, **changes: Any) -> httpx2.Response:
    return await api.post(
        "/api/settings/system/join_welcome",
        json=WELCOME | changes,
        headers=login(ADMIN),
    )


async def turn_off_verification() -> None:
    async with async_session() as session:
        await ConfigRepository(session).set_settings(
            ConfigRepository.KEY_ENABLE_VERIFICATION, "false"
        )


async def enter(env: AppEnv, group: GatedGroup, way: str) -> str:
    """以指定方式入群并完成验证，返回对方最后收到的私聊；不需要验证时没有私聊。"""
    if way == "request":
        await apply(env)
    else:
        group.inside.add(MEMBER)
        await join(env)
        if way == "direct":
            return ""
        await open_bot(env)
    await click(env)
    return list(group.chats[MEMBER].values())[-1]


def posts(group: GatedGroup) -> list[str]:
    """Bot 在群里留下的消息。"""
    return [text for text in group.chats[GROUP].values() if text != "成员加入了群组"]


def minutes_left(group: GatedGroup) -> float:
    until = group.muted_until[MEMBER]
    assert until is not None
    return (until - utc_now()) / timedelta(minutes=1)


@pytest.fixture(params=["request", "verify", "direct"])
async def way(request: pytest.FixtureRequest, env: AppEnv) -> str:
    """先验证再入群、入群后验证，以及关闭入群验证。"""
    if request.param == "direct":
        await turn_off_verification()
    return request.param


# ------------------------------------------------------------------ 欢迎与禁言


async def test_default_welcome_does_not_mute(env: AppEnv, group: GatedGroup, way: str):
    reply = await enter(env, group, way)
    assert posts(group) == [f"🎉 欢迎新成员 {NAME} 加入本群！"]
    assert MEMBER not in group.muted_by
    assert "不能发言" not in reply


async def test_newcomer_is_muted_for_a_while(
    env: AppEnv, group: GatedGroup, api: httpx2.AsyncClient, way: str
):
    assert (await configure(api, join_mute_minutes=90)).status_code == 200
    reply = await enter(env, group, way)
    assert group.muted_by == {MEMBER: BOT}
    assert 89 < minutes_left(group) <= 90
    assert posts(group) == [f"你好 {NAME}\n\n90 分钟后可以发言\n\n**规则**见置顶"]
    [job] = [name for name in env.scheduler.jobs if name.startswith("welcome_")]
    assert timedelta(minutes=29) < env.scheduler.jobs[job] - utc_now()
    if way != "direct":
        assert "入群后 90 分钟内不能发言" in reply
        assert "可以在群组中发言了" not in reply


async def test_welcome_can_be_turned_off(
    env: AppEnv, group: GatedGroup, api: httpx2.AsyncClient, way: str
):
    """群里的验证提示带有踢出和封禁按钮，不发欢迎消息时也不能留下。"""
    await configure(api, join_welcome_enabled=False, join_mute_minutes=10)
    await enter(env, group, way)
    assert 9 < minutes_left(group) <= 10
    due = {
        name: at
        for name, at in env.scheduler.jobs.items()
        if name.startswith("welcome_")
    }
    if way == "verify":
        [(name, at)] = due.items()
        [prompt_id] = [
            key for key, text in group.chats[GROUP].items() if text in posts(group)
        ]
        assert name == f"welcome_{prompt_id}"
        assert at <= utc_now()
    else:
        assert posts(group) == []
        assert not due


async def test_text_that_only_mentions_the_mute_is_skipped(
    env: AppEnv, group: GatedGroup, api: httpx2.AsyncClient
):
    await configure(api, join_welcome_text="{禁言时长}后可以发言")
    await enter(env, group, "request")
    assert posts(group) == []


@pytest.mark.parametrize("way", ["request", "direct"], indirect=True)
@pytest.mark.parametrize("muted_in", ["bot", "telegram"])
@pytest.mark.parametrize("minutes", [0, 10])
async def test_admin_mute_is_never_shortened(
    env: AppEnv,
    group: GatedGroup,
    api: httpx2.AsyncClient,
    way: str,
    muted_in: str,
    minutes: int,
):
    """临时禁言到期后会自动解除，不能用它覆盖管理员的禁言。"""
    await configure(api, join_mute_minutes=minutes)
    if muted_in == "bot":
        async with async_session() as session:
            await VerificationService.mute_member(session, group, MEMBER)  # type: ignore[arg-type]
    else:
        group.muted_by[MEMBER] = ADMIN
    before = group.muted_by.copy()
    reply = await enter(env, group, way)
    assert group.muted_by == before
    assert group.muted_until.get(MEMBER) is None
    assert "不能发言" not in reply
    assert "后可以发言" not in posts(group)[0]


async def test_mute_is_left_alone_when_it_cannot_be_read(
    env: AppEnv,
    group: GatedGroup,
    api: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    await configure(api, join_mute_minutes=10)
    group.muted_by[MEMBER] = ADMIN
    monkeypatch.setattr(
        group, "get_mute_source", AsyncMock(side_effect=ConnectionError())
    )
    reply = await enter(env, group, "request")
    assert group.muted_by == {MEMBER: ADMIN}
    assert "不能发言" not in reply
    assert len(posts(group)) == 1


@pytest.mark.parametrize("way", ["request", "direct"], indirect=True)
async def test_failing_to_mute_still_welcomes(
    env: AppEnv, group: GatedGroup, api: httpx2.AsyncClient, way: str
):
    """没能禁言时，不能告诉对方已经禁言。"""
    await configure(api, join_mute_minutes=10)
    group.mute_error = errors.ChatAdminRequiredError(None)
    reply = await enter(env, group, way)
    assert posts(group) == [f"你好 {NAME}\n\n**规则**见置顶"]
    assert "不能发言" not in reply


async def test_failing_to_shorten_the_mute_can_be_retried(
    env: AppEnv, group: GatedGroup, api: httpx2.AsyncClient
):
    await configure(api, join_mute_minutes=10)
    group.inside.add(MEMBER)
    await join(env)
    await open_bot(env)
    group.mute_error = ConnectionError()
    await click(env)
    assert "请稍后再次点击答案重试" in list(group.chats[MEMBER].values())[-1]
    assert group.muted_until[MEMBER] is None
    group.mute_error = None
    await click(env)
    assert 9 < minutes_left(group) <= 10


async def test_invited_members_are_unaffected(
    env: AppEnv, group: GatedGroup, api: httpx2.AsyncClient
):
    await turn_off_verification()
    await configure(api, join_mute_minutes=10)
    event = membership(env, "管理员邀请了成员", user_added=True)
    event.action_message.sender_id = ADMIN
    await user_join_handler(env.app, event)
    assert posts(group) == ["管理员邀请了成员"]
    assert not group.muted_by


async def test_rejoining_starts_the_mute_again(
    env: AppEnv, group: GatedGroup, api: httpx2.AsyncClient, way: str
):
    """上次留下的禁言是 Bot 施加的，不能当作管理员的禁言。"""
    await configure(api, join_mute_minutes=10)
    group.muted_by[MEMBER] = BOT
    group.muted_until[MEMBER] = utc_now() + timedelta(minutes=1)
    await enter(env, group, way)
    assert 9 < minutes_left(group) <= 10


# ------------------------------------------------------------------ 内容


def test_values_are_inserted_literally():
    """昵称和群名来自他人，不能改变消息的格式，也不会再次被替换。"""
    welcome = JoinWelcome("{昵称}|{群名}|{禁言时长}|{其他}", 5, 0)
    text = welcome.render(7, "{群名}](x)**", "**影音**", 1440)
    name, title, *rest = text.split("|")
    assert name.startswith("[{群名}") and name.endswith("](tg://user?id=7)")
    assert name.count("](") == 1
    assert "**" not in name + title
    assert rest == ["1 天", "{其他}"]


async def test_chat_title_is_used(
    env: AppEnv, group: GatedGroup, api: httpx2.AsyncClient
):
    await configure(api, join_welcome_text="欢迎加入 {群名}")
    await enter(env, group, "request")
    [text] = posts(group)
    assert text.replace("\u200b", "") == "欢迎加入 影音**群"


@pytest.mark.parametrize(
    ("minutes", "text"),
    [
        (1, "1 分钟"),
        (90, "90 分钟"),
        (120, "2 小时"),
        (1500, "25 小时"),
        (1440, "1 天"),
        (43200, "30 天"),
    ],
)
def test_durations_use_the_largest_exact_unit(minutes: int, text: str):
    assert describe_minutes(minutes) == text


# ------------------------------------------------------------------ 到期的禁言


@pytest.mark.parametrize(
    ("until", "muted"),
    [
        (None, True),
        (datetime.fromtimestamp(0, UTC), True),
        (timedelta(minutes=1), True),
        (timedelta(minutes=-1), False),
    ],
)
async def test_expired_mute_no_longer_counts(
    env: AppEnv, until: datetime | timedelta | None, muted: bool
):
    if isinstance(until, timedelta):
        until = utc_now() + until
    rights = ChatBannedRights(until, send_messages=True)
    member = ChannelParticipantBanned(PeerUser(MEMBER), BOT, None, rights)
    assert is_muted(member) == muted
    assert not is_muted(ChannelParticipant(MEMBER, None))
    found = SimpleNamespace(participant=member)
    env.telegram.get_participant = AsyncMock(return_value=found)  # type: ignore[attr-defined]
    assert (await find_member_refusal(env.app, MEMBER) is not None) == muted


# ------------------------------------------------------------------ 设置


async def test_settings_are_saved_separately_from_deadlines(api: httpx2.AsyncClient):
    """保留时长以前和验证时限一起保存，键名不变，旧设置继续有效。"""
    async with async_session() as session:
        await ConfigRepository(session).set_settings(
            "policy:welcome_message_keep_minutes", "42"
        )
    response = await api.get("/api/settings/system", headers=login(ADMIN))
    assert response.json()["welcome_message_keep_minutes"] == 42

    await configure(api, join_welcome_text="  你好\n ")
    policy = {
        "verification_timeout_minutes": 7,
        "verification_max_failures": 3,
        "account_delete_grace_days": 7,
        "account_renew_advance_days": 7,
        "request_expire_days": 7,
    }
    url = "/api/settings/system/policy"
    assert (await api.post(url, json=policy, headers=login(ADMIN))).status_code == 200
    saved = (await api.get("/api/settings/system", headers=login(ADMIN))).json()
    assert saved["join_welcome_text"] == "你好"
    assert saved["welcome_message_keep_minutes"] == 30
    assert saved["verification_timeout_minutes"] == 7


async def test_only_admins_can_change_the_welcome(api: httpx2.AsyncClient):
    url = "/api/settings/system/join_welcome"
    response = await api.post(url, json=WELCOME, headers=login(MEMBER))
    assert response.status_code == 403

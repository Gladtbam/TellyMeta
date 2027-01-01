"""群聊发言积分：指令不计分，被警告后尚未结算的发言清零。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from telethon.tl.types import (
    MessageEntityBold,
    MessageEntityBotCommand,
    MessageReplyHeader,
)

from core.database import async_session
from repositories.config_repo import ConfigRepository
from services.score_service import ScoreService
from tests.support import AppEnv, login
from tests.test_group_filter import ADMIN, MEMBER, OTHER, Group


@pytest.fixture
async def chat(
    env: AppEnv, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> Group:
    await env.add_user(ADMIN, is_admin=True)
    await env.add_user(MEMBER, OTHER, score=100)
    monkeypatch.setattr("bot.system.asyncio.sleep", AsyncMock())
    async with async_session() as session:
        await ConfigRepository(session).set_switch(
            ConfigRepository.KEY_ENABLE_POINTS_CHAT, True
        )
    return Group(env, api)


def counts(chat: Group) -> dict[int, int]:
    return chat.env.app.state.message_tracker.message_counts


async def talk(chat: Group, rounds: int = 3) -> None:
    """两名成员轮流发言；同一人连续发言只计一次。"""
    for _ in range(rounds):
        await chat.say("大家好", sender=MEMBER)
        await chat.say("你好呀", sender=OTHER)


@pytest.mark.parametrize(
    "text",
    [
        "/checkin",
        "/checkin@test_bot",
        "/play@music_bot 歌名",
        "/foo 1",
        " /help",
        "/签到",
    ],
)
async def test_commands_earn_nothing(chat: Group, text: str):
    await chat.say(text)
    assert counts(chat) == {}


async def test_formatted_commands_earn_nothing(chat: Group):
    await chat.say(
        "/checkin", entities=[MessageEntityBold(0, 8), MessageEntityBotCommand(0, 8)]
    )
    assert counts(chat) == {}


async def test_commands_do_not_interrupt_counting(chat: Group):
    """指令不算连续发言，也不会让同一人的连续发言重新计分。"""
    ConfigRepository.cache["points:spam_threshold"] = "3"
    await chat.say("大家好")
    for _ in range(5):
        await chat.say("/help")
        await chat.say("/help", sender=OTHER)
    assert await chat.warnings() == 0
    await chat.say("还是我")
    assert counts(chat) == {MEMBER: 1}


@pytest.mark.parametrize("has_penalty", [True, False])
@pytest.mark.parametrize("way", ["spam", "filter", "command", "miniapp"])
async def test_warning_clears_unsettled_messages(
    chat: Group, api: httpx2.AsyncClient, way: str, has_penalty: bool
):
    """四种警告都清零本人的发言，与是否扣分无关；其他人和已到账的积分不受影响。"""
    async with async_session() as session:
        for key in (
            ConfigRepository.KEY_ENABLE_POINTS_WARN,
            ConfigRepository.KEY_ENABLE_POINTS_SPAM,
        ):
            await ConfigRepository(session).set_switch(key, has_penalty)
    await talk(chat)
    assert counts(chat) == {MEMBER: 3, OTHER: 3}
    cleared = 3
    if way == "spam":
        ConfigRepository.cache["points:spam_threshold"] = "2"
        for _ in range(3):
            await chat.say("刷屏")
        cleared = 4
    elif way == "filter":
        await chat.configure(blocked_keywords="加微信")
        await chat.say("加微信")
    elif way == "command":
        chat.env.telegram.client.get_messages = AsyncMock(
            return_value=SimpleNamespace(sender_id=MEMBER)
        )
        reply = MessageReplyHeader(reply_to_msg_id=1)
        await chat.say("/warn", sender=ADMIN, reply_to=reply)
    else:
        path = f"/api/miniapp/admin/user/{MEMBER}/warn"
        assert (await api.post(path, headers=login(ADMIN))).is_success

    assert await chat.warnings() == 1
    assert counts(chat) == {OTHER: 3}
    if way in ("spam", "filter"):
        assert f"尚未结算的 {cleared} 条发言不再计入积分" in chat.notices[-1][0]
    else:
        [notice] = chat.env.notified("AdminUserActionPayload")
        assert notice.payload.cleared_messages == cleared

    await chat.say("嗯", sender=OTHER)
    await talk(chat, 1)
    assert counts(chat)[MEMBER] == 1, "之后的发言重新累计"
    async with async_session() as session:
        state = chat.env.app.state.message_tracker
        result = await ScoreService(session, state).settle_and_clear_scores()
    assert result is not None and result.user_score_changes[MEMBER] == 1


async def test_notice_is_plain_without_unsettled_messages(chat: Group):
    await chat.configure(blocked_keywords="加微信")
    await chat.say("加微信")
    assert await chat.warnings() == 1
    assert "尚未结算" not in chat.notices[-1][0]

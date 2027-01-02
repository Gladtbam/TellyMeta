"""群聊发言积分：哪些发言计分、计分间隔、结算方式，以及被警告后清零。"""

from datetime import timedelta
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
from core.time_utils import utc_now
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
    ConfigRepository.cache["points:message_interval_seconds"] = "0"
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


async def test_interval_limits_how_often_a_member_scores(chat: Group):
    """默认每人每 60 秒最多计 1 条；两个人对刷也不能更快，互不影响。"""
    del ConfigRepository.cache["points:message_interval_seconds"]
    start = utc_now()
    for second in range(0, 120, 5):
        sent_at = start + timedelta(seconds=second)
        await chat.say("1", sent_at=sent_at)
        await chat.say("2", sender=OTHER, sent_at=sent_at)
    assert counts(chat) == {MEMBER: 2, OTHER: 2}
    await chat.say("3", sent_at=start + timedelta(seconds=120))
    assert counts(chat) == {MEMBER: 3, OTHER: 2}


async def test_a_run_counts_once_when_its_first_message_did_not(chat: Group):
    """一轮连续发言的第一条不计分时，由后面第一条能计分的补上，仍然只计一条。"""
    ConfigRepository.cache["points:message_interval_seconds"] = "60"
    start = utc_now()
    await chat.say("早", sent_at=start)
    await chat.say("早呀", sender=OTHER, sent_at=start)
    for second, expected in ((59, 1), (60, 2), (200, 2)):
        await chat.say("聊剧", sent_at=start + timedelta(seconds=second))
        assert counts(chat)[MEMBER] == expected, second

    await chat.say("嗯", sender=OTHER, sent_at=start + timedelta(seconds=300))
    for text, expected in (("签到", 2), ("今晚有新番吗", 3), ("有人看吗", 3)):
        await chat.say(text, sent_at=start + timedelta(seconds=300))
        assert counts(chat)[MEMBER] == expected, text


async def test_interval_does_not_hide_flooding(chat: Group):
    ConfigRepository.cache["points:message_interval_seconds"] = "60"
    for _ in range(6):
        await chat.say("刷屏")
    assert await chat.warnings() == 1
    assert counts(chat) == {}


async def test_admins_earn_nothing(chat: Group):
    await chat.say("大家好", sender=ADMIN)
    assert counts(chat) == {}


@pytest.mark.parametrize(
    ("per_speaker", "sent", "expected"),
    [
        (0, {1: 3}, {1: 3}),  # 只有一个人说了几句，也不会独得全部
        (0, {1: 12, 2: 88}, {1: 12, 2: 20}),  # 正好等于总量：每条 1 分，受上限限制
        (0, {1: 12, 2: 89}, {1: 11, 2: 20}),
        (0, {1: 200, 2: 60, 3: 20, 4: 5, 5: 1}, {1: 20, 2: 20, 3: 6, 4: 1, 5: 1}),
        (5, {1: 200, 2: 60, 3: 20, 4: 5, 5: 1}, {1: 20, 2: 20, 3: 8, 4: 2, 5: 1}),
        (0, dict.fromkeys(range(1, 51), 40), dict.fromkeys(range(1, 51), 2)),
        (5, dict.fromkeys(range(1, 51), 40), dict.fromkeys(range(1, 51), 7)),
        (0, dict.fromkeys(range(1, 301), 1), dict.fromkeys(range(1, 301), 1)),
    ],
)
async def test_limited_total_is_shared_by_messages(
    chat: Group,
    api: httpx2.AsyncClient,
    per_speaker: int,
    sent: dict[int, int],
    expected: dict[int, int],
):
    """总量随发言的人数增加；发言条数超过总量后按占比分。"""
    await chat.env.add_user(*(set(sent) - {ADMIN, MEMBER, OTHER}))
    fields = {
        "points_message_mode": "share",
        "points_message_pool": 100,
        "points_message_pool_per_speaker": per_speaker,
    }
    response = await api.post(
        "/api/settings/system/points", json=fields, headers=login(ADMIN)
    )
    assert response.json()["success"], response.text
    counts(chat).update(sent)
    async with async_session() as session:
        state = chat.env.app.state.message_tracker
        result = await ScoreService(session, state).settle_and_clear_scores()
    assert result is not None and result.user_score_changes == expected
    assert result.total_score_settled == sum(expected.values())


async def test_each_message_is_one_point_by_default(chat: Group):
    counts(chat).update({MEMBER: 200, OTHER: 7})
    async with async_session() as session:
        state = chat.env.app.state.message_tracker
        result = await ScoreService(session, state).settle_and_clear_scores()
    assert result is not None
    assert result.user_score_changes == {MEMBER: 20, OTHER: 7}


@pytest.mark.parametrize(
    "fields",
    [
        {"points_message_pool": 0},
        {"points_message_pool_per_speaker": -1},
        {"points_message_interval_seconds": -1},
        {"points_message_interval_seconds": 86401},
        {"points_message_mode": "other"},
    ],
)
async def test_invalid_settings_are_rejected(
    chat: Group, api: httpx2.AsyncClient, fields: dict[str, object]
):
    response = await api.post(
        "/api/settings/system/points", json=fields, headers=login(ADMIN)
    )
    assert response.status_code == 422 or not response.json()["success"]
    config = ConfigRepository.get_points_config()
    assert config["points_message_mode"] == "count"
    assert config["points_message_pool"] == 100
    assert config["points_message_pool_per_speaker"] == 5
    assert config["points_message_interval_seconds"] == 0

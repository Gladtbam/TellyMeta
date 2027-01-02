"""防脚本：新成员等候期，以及操作过快、过于规律时提醒管理员。"""

import re
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon import errors, events
from telethon.tl.types import (
    ChannelParticipant,
    ChannelParticipantAdmin,
    ChannelParticipantBanned,
    ChannelParticipantCreator,
    ChatAdminRights,
    ChatBannedRights,
    PeerUser,
)

from bot.games import chest_claim_callback_handler
from bot.giveaways import lottery_join_handler, red_packet_claim_handler
from bot.membership import suspicious_mute_handler
from core.database import async_session
from core.time_utils import get_configured_timezone, utc_now
from models.giveaways import RedPacketCreateDto
from models.orm import BehaviorSign, GameType
from repositories import settings_schema as schema
from repositories.config_repo import ConfigRepository
from services import behavior_watch
from services.behavior_watch import get_behavior_watch, measure_spread
from services.game_service import GameService
from services.giveaways.red_packets import RedPacketService
from services.group_members import find_reward_refusal
from services.user_service import UserService
from services.verification_service import VerificationService
from tests.giveaways import ADMIN, MEMBERS, SENDER, click, fetch, fetch_all
from tests.support import AppEnv
from tests.test_blind_boxes import POINTS, configure, request
from tests.test_giveaways import configure as allow_members
from tests.test_giveaways import create

NEW = MEMBERS[0]


async def set_wait(days: int) -> None:
    async with async_session() as session:
        await ConfigRepository(session).save_group(
            schema.POLICY, {"newcomer_wait_days": days}
        )


def joined(monkeypatch: pytest.MonkeyPatch, env: AppEnv, ago: timedelta | None) -> None:
    """设置 NEW 加入群组的时间，其他人都是老成员。"""

    async def get_participant(user_id: int) -> Any:
        since = ago if user_id == NEW else timedelta(days=900)
        date = None if since is None else utc_now() - since
        return SimpleNamespace(participant=ChannelParticipant(user_id, date))

    monkeypatch.setattr(env.telegram, "get_participant", get_participant)


# ------------------------------------------------------------------ 新成员等候期


@pytest.mark.parametrize(
    ("ago", "left"),
    [
        (timedelta(), "3 天"),
        (timedelta(days=1, hours=1), "2 天"),
        (timedelta(days=2), "24 小时"),
        (timedelta(days=2, hours=23, minutes=30), "1 小时"),
        (timedelta(days=3), None),
        (None, None),
    ],
)
async def test_newcomers_have_to_wait(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch, ago: Any, left: str | None
):
    joined(monkeypatch, group, ago)
    assert await find_reward_refusal(group.app, NEW) is None, "默认不限制"
    await set_wait(3)
    refusal = await find_reward_refusal(group.app, NEW)
    expected = left and f"入群满 3 天后才能参与，您还需要等 {left}。"
    assert refusal == expected
    assert await find_reward_refusal(group.app, MEMBERS[1]) is None


async def test_admins_do_not_have_to_wait(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    await set_wait(3)
    now, rights = utc_now(), ChatAdminRights()
    people = {
        ADMIN: ChannelParticipant(ADMIN, now),
        1: ChannelParticipantAdmin(1, 2, now, rights),
        2: ChannelParticipantCreator(2, rights),
        3: ChannelParticipant(3, now),
    }

    async def get_participant(user_id: int) -> Any:
        return SimpleNamespace(participant=people[user_id])

    monkeypatch.setattr(group.telegram, "get_participant", get_participant)
    refused = [uid for uid in people if await find_reward_refusal(group.app, uid)]
    assert refused == [3]


@pytest.mark.parametrize("state", ["left", "muted", "offline"])
async def test_membership_is_checked_first(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch, state: str
):
    await set_wait(3)
    muted = ChannelParticipantBanned(
        PeerUser(NEW), 1, utc_now(), ChatBannedRights(None, send_messages=True)
    )
    reply = AsyncMock(
        return_value=None if state == "left" else SimpleNamespace(participant=muted),
        side_effect=ConnectionError if state == "offline" else None,
    )
    monkeypatch.setattr(group.telegram, "get_participant", reply)
    refusal = await find_reward_refusal(group.app, NEW)
    assert refusal and "入群满" not in refusal


async def send_packet(env: AppEnv, **fields: Any) -> None:
    payload = RedPacketCreateDto.model_validate(
        {"total_points": 30, "shares": 3, "is_system": True} | fields
    )
    async with async_session() as session:
        result = await RedPacketService(env.app, session).send(ADMIN, payload)
    assert result.success, result.message
    await env.settle()


async def start_chest(env: AppEnv) -> None:
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_CHAT_DROP_GAMES] = "true"
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_POINTS] = "true"
    async with async_session() as session:
        started, text, _ = await GameService(env.app, session).start_round(
            GameType.CHEST,
            trigger_source="manual",
            topic_id=None,
            triggered_by_user_id=ADMIN,
        )
    assert started, text


async def test_every_reward_in_the_group_has_the_wait(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    await set_wait(7)
    joined(monkeypatch, group, timedelta(days=1))
    await configure(group, POINTS)
    await send_packet(group)
    await create(group)
    await start_chest(group)

    for handler in (
        red_packet_claim_handler,
        lottery_join_handler,
        chest_claim_callback_handler,
    ):
        assert "入群满 7 天后才能参与" in await click(handler, group, NEW), handler
        assert "入群满" not in await click(handler, group, MEMBERS[1]), handler

    assert "入群满 7 天后才能参与" in await request(group, NEW)
    assert await request(group, MEMBERS[1]) is None


# ------------------------------------------------------------------------ 抢得过快


async def grab(env: AppEnv, seconds: float, user_id: int = NEW, times: int = 1) -> None:
    """在卡片发出后若干秒点击，每次都是新的红包。"""
    watch = get_behavior_watch(env.app)
    for _ in range(times):
        card = f"red_packet:{time.monotonic_ns()}"
        watch.mark_shown(card)
        watch.note_claim(card, user_id, clicked_at=watch._shown_at[card] + seconds)
        await env.settle()


def alerts(env: AppEnv) -> list[Any]:
    return [item.payload for item in env.notified("SuspiciousBehaviorPayload")]


async def test_grabbing_within_a_second_is_reported(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    await grab(group, 0.3)
    await grab(group, 3.0, times=5)
    await grab(group, 0.4)
    assert not alerts(group)
    await grab(group, -0.05)
    [alert] = alerts(group)
    assert (alert.user_id, alert.user_name) == (NEW, f"user{NEW}")
    assert "3 次" in alert.detail and "0.3 秒、0.4 秒、0.0 秒" in alert.detail
    buttons = [button for row in alert.buttons for button in row]
    assert buttons[0].type.data.decode() == f"sus_mute_{NEW}"
    assert buttons[1].type.url.endswith(f"?startapp=user_info_{NEW}")

    # 一周内不重复提醒，之后再犯才提醒
    await grab(group, 0.1, times=6)
    assert len(alerts(group)) == 1
    later = utc_now() + timedelta(days=8)
    monkeypatch.setattr(behavior_watch, "utc_now", lambda: later)
    await grab(group, 0.1)
    assert len(alerts(group)) == 2


async def test_fast_grabs_long_ago_are_forgotten(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    await grab(group, 0.1, times=2)
    later = utc_now() + timedelta(days=31)
    monkeypatch.setattr(behavior_watch, "utc_now", lambda: later)
    await grab(group, 0.1, times=2)
    assert not alerts(group)


async def test_admins_are_not_watched(group: AppEnv):
    await grab(group, 0.1, ADMIN, times=5)
    get_behavior_watch(group.app).note_checkin(ADMIN)
    await group.settle()
    assert not alerts(group) and not await fetch_all(BehaviorSign)


async def test_cards_from_before_a_restart_are_skipped(group: AppEnv):
    get_behavior_watch(group.app).note_claim("red_packet:1", NEW, clicked_at=0)
    await group.settle()
    assert not await fetch_all(BehaviorSign)


@pytest.mark.parametrize("source", ["red_packet", "chest"])
async def test_real_claims_are_timed(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch, source: str
):
    """实际发出红包、宝箱并点击；没抢到的不算。"""
    noted = MagicMock()
    watch = get_behavior_watch(group.app)
    monkeypatch.setattr(watch, "note_claim", noted)
    if source == "red_packet":
        await send_packet(group, shares=1, total_points=5)
        handler, card = red_packet_claim_handler, "red_packet:1"
    else:
        await start_chest(group)
        handler, card = chest_claim_callback_handler, "game:1"
    assert card in watch._shown_at
    before = time.monotonic()
    await click(handler, group, NEW)
    await click(handler, group, NEW)
    if source == "red_packet":
        await click(handler, group, MEMBERS[1])
    await group.settle()
    noted.assert_called_once()
    assert noted.call_args.args == (card, NEW)
    assert before <= noted.call_args.kwargs["clicked_at"] <= time.monotonic()


async def test_senders_are_not_timed(group: AppEnv, monkeypatch: pytest.MonkeyPatch):
    await allow_members(group, red_packet_members_can_send=True)
    noted = MagicMock()
    monkeypatch.setattr(get_behavior_watch(group.app), "note_claim", noted)
    payload = RedPacketCreateDto.model_validate({"total_points": 9, "shares": 3})
    async with async_session() as session:
        result = await RedPacketService(group.app, session).send(SENDER, payload)
    assert result.success, result.message
    assert "抢到" in await click(red_packet_claim_handler, group, SENDER)
    noted.assert_not_called()
    assert "抢到" in await click(red_packet_claim_handler, group, NEW)
    noted.assert_called_once()


# ---------------------------------------------------------------------- 签到太规律


def at(day: int, clock: str) -> datetime:
    local = datetime.fromisoformat(f"2026-12-{day:02d}T{clock}")
    return local.replace(tzinfo=get_configured_timezone()).astimezone(UTC)


@pytest.mark.parametrize(
    ("clocks", "spread"),
    [
        (["08:00:00", "08:00:01.5", "08:00:00.5"], 1.5),
        (["23:59:59", "00:00:00.5", "23:59:59.5"], 1.5),
        (["08:00:00", "20:00:00"], 43200),
        (["08:00:00"], 0),
    ],
)
def test_spread_ignores_the_date(clocks: list[str], spread: float):
    moments = [at(day, clock) for day, clock in enumerate(clocks, start=1)]
    assert measure_spread(moments) == pytest.approx(spread)


async def check_in(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch, *moments: datetime
) -> None:
    for moment in moments:
        monkeypatch.setattr(behavior_watch, "utc_now", lambda now=moment: now)
        get_behavior_watch(env.app).note_checkin(NEW)
        await env.settle()


async def test_checking_in_at_the_same_second_is_reported(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    days = [at(day, f"08:00:0{day % 2}.2") for day in range(1, 15)]
    await check_in(group, monkeypatch, *days[:4])
    assert not alerts(group)
    await check_in(group, monkeypatch, days[4])
    [alert] = alerts(group)
    assert "最近 5 次签到都在 08:00:01 前后" in alert.detail
    await check_in(group, monkeypatch, *days[5:])
    assert len(alerts(group)) == 1, "一个月内不重复提醒"


async def test_ordinary_checkins_are_fine(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    """有人习惯在同一时间签到，但不会每天都在同一秒。"""
    clocks = ["08:00:00", "08:00:04", "08:00:01", "07:59:58", "08:00:02", "08:00:03"]
    moments = [at(day, clock) for day, clock in enumerate(clocks, start=1)]
    await check_in(group, monkeypatch, *moments)
    assert not alerts(group)


async def test_only_recent_checkins_count(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    days = [at(day, "08:00:00") for day in (1, 4, 7, 10, 13, 16)]
    await check_in(group, monkeypatch, *days)
    assert not alerts(group)


async def test_checkin_is_recorded_once(group: AppEnv):
    for _ in range(2):
        async with async_session() as session:
            await UserService(group.app, session).perform_checkin(NEW, "new")
    await group.settle()
    sign = await fetch(BehaviorSign, (NEW, "checkin_time"))
    assert sign.samples_json.count("T") == 1


# ---------------------------------------------------------------------- 告警按钮


async def press(env: AppEnv, by: int = ADMIN) -> Any:
    event = MagicMock(spec=events.CallbackQuery.Event, sender_id=by)
    event.pattern_match = re.match(rb"^sus_mute_(\d+)$", f"sus_mute_{NEW}".encode())
    event.answer, event.edit = AsyncMock(), AsyncMock()
    event.get_message = AsyncMock(
        return_value=SimpleNamespace(message="疑似", entities=[])
    )
    await suspicious_mute_handler(env.app, event)
    return event


async def test_admin_can_mute_from_the_alert(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    mute = AsyncMock()
    monkeypatch.setattr(VerificationService, "mute_member", mute)
    refused = await press(group, by=NEW)
    assert "没有权限" in refused.answer.await_args.args[0]
    mute.assert_not_awaited()

    event = await press(group)
    assert mute.await_args_list[0].args[2] == NEW
    text, kwargs = event.edit.await_args.args[0], event.edit.await_args.kwargs
    assert text.startswith("疑似") and f"user{ADMIN}: 已禁言 user{NEW}" in text
    [[link]] = kwargs["buttons"]
    assert link.type.url.endswith(f"user_info_{NEW}")

    mute.side_effect = errors.UserAdminInvalidError(None)
    event = await press(group)
    assert "没能禁言" in event.answer.await_args.args[0]
    event.edit.assert_not_awaited()

"""红包与抽奖：资格、积分守恒、开奖发奖、重启恢复与界面权限。"""

import asyncio
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from sqlalchemy import NullPool, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from telethon.tl.types import ChannelParticipantBanned, ChatBannedRights, PeerUser

from bot.giveaways import lottery_join_handler, red_packet_claim_handler
from core.database import async_session
from core.time_utils import utc_now
from jobs.giveaways import draw_lottery, expire_red_packet, recover_giveaways
from models.giveaways import GiveawayConfigDto, LotteryCreateDto, RedPacketCreateDto
from models.orm import (
    ActiveCode,
    GiveawayAudience,
    GiveawayStatus,
    Lottery,
    LotteryEntry,
    LotteryPrize,
    LotteryWinner,
    MediaUser,
    PrizeKind,
    PrizeStatus,
    RedPacket,
    RedPacketClaim,
    ScoreReason,
    ScoreRecord,
    ServerInstance,
    TelegramUser,
)
from repositories.config_repo import ConfigRepository
from repositories.lottery_repo import LotteryRepository
from repositories.red_packet_repo import RedPacketRepository
from repositories.score_repo import ScoreRepository
from services.giveaways import common
from services.giveaways.lotteries import LotteryService
from services.giveaways.prizes import INTERRUPTED
from services.giveaways.red_packets import RedPacketService, split_points
from services.result import Result
from services.settings_service import SettingsServices
from tests.deployment import Deployment
from tests.giveaways import (
    ADMIN,
    MEMBERS,
    SENDER,
    Dms,
    cards,
    click,
    fetch,
    fetch_all,
    scores,
    total_score,
)
from tests.support import AppEnv, login


async def configure(env: AppEnv, **changes: Any) -> None:
    config = ConfigRepository.get_giveaway_config().model_dump() | changes
    async with async_session() as session:
        await SettingsServices(env.app, session).update_giveaway_config(
            GiveawayConfigDto.model_validate(config)
        )


async def send(env: AppEnv, user_id: int = SENDER, **fields: Any) -> Result:
    payload = RedPacketCreateDto.model_validate(
        {"total_points": 30, "shares": 3} | fields
    )
    async with async_session() as session:
        result = await RedPacketService(env.app, session).send(user_id, payload)
    await env.settle()
    return result


async def claim(env: AppEnv, user_id: int, packet_id: int = 1) -> Result:
    async with async_session() as session:
        return await RedPacketService(env.app, session).claim(packet_id, user_id)


async def close(env: AppEnv, user_id: int) -> Result:
    async with async_session() as session:
        result = await RedPacketService(env.app, session).close(1, user_id)
    await env.settle()
    return result


def mute(monkeypatch: pytest.MonkeyPatch, env: AppEnv, **states: Any) -> None:
    """设置个别成员在群里的状态，其余成员正常。"""
    muted = ChannelParticipantBanned(
        PeerUser(1), 1, None, ChatBannedRights(None, send_messages=True)
    )
    replies = {
        "left": None,
        "muted": SimpleNamespace(participant=muted),
    }

    async def get_participant(user_id: int) -> Any:
        state = states.get(f"u{user_id}")
        if state == "offline":
            raise ConnectionError
        return replies[state] if state else SimpleNamespace(participant=1)

    monkeypatch.setattr(env.telegram, "get_participant", get_participant)


# 红包


@pytest.mark.parametrize(
    ("total", "shares"), [(1, 1), (3, 3), (10, 3), (100, 100), (1000, 7), (10**6, 100)]
)
def test_random_split_is_complete(total: int, shares: int):
    for _ in range(50):
        amounts = split_points(total, shares, is_random=True)
        assert len(amounts) == shares
        assert sum(amounts) == total
        assert min(amounts) >= 1


def test_random_split_is_fair():
    rounds = [split_points(100, 5, is_random=True) for _ in range(3000)]
    for position in range(5):
        average = sum(amounts[position] for amounts in rounds) / len(rounds)
        assert 18 < average < 22
    assert len({tuple(amounts) for amounts in rounds}) > 1000
    assert split_points(100, 5, is_random=False) == [20] * 5


async def test_only_admins_can_send_by_default(group: AppEnv):
    refused = await send(group)
    assert not refused.success
    assert "只有管理员" in refused.message
    assert await fetch_all(RedPacket) == []
    assert await scores(SENDER) == [100]

    assert (await send(group, ADMIN)).success
    assert await scores(ADMIN) == [70]

    await configure(group, red_packet_members_can_send=True)
    assert (await send(group)).success
    assert await scores(SENDER) == [70]


async def test_switching_off_keeps_sent_packets(group: AppEnv):
    await configure(group, red_packet_members_can_send=True)
    assert (await send(group, is_random=False)).success
    await configure(group, red_packet_members_can_send=False)

    assert not (await send(group)).success
    assert (await claim(group, 100)).success
    await expire_red_packet(group.app, 1)
    await group.settle()
    assert await scores(SENDER, 100) == [90, 110]


async def test_member_limits(group: AppEnv):
    await configure(
        group,
        red_packet_members_can_send=True,
        red_packet_daily_points=50,
        red_packet_min_shares=3,
    )
    assert "只有管理员" in (await send(group, is_system=True)).message
    assert "至少要分成 3 个" in (await send(group, shares=2)).message
    assert "积分不足" in (await send(group, total_points=101)).message
    assert "最多发出 50" in (await send(group, total_points=51)).message
    assert await scores(SENDER) == [100]

    assert (await send(group)).success
    assert "额度不够" in (await send(group, total_points=21)).message
    assert await scores(SENDER) == [70]
    # 提前结束会退回积分，但仍占用当天的额度，否则可以反复发出、结束来刷屏
    assert (await close(group, SENDER)).success
    assert await scores(SENDER) == [100]
    assert "额度不够" in (await send(group, total_points=21)).message
    assert (await send(group, total_points=20)).success
    # 管理员不受限制
    assert (await send(group, ADMIN, total_points=100, shares=1)).success


@pytest.mark.parametrize(
    "note",
    [
        "看 https://a.test",
        "t.me/abc",
        "加 @someone",
        "买粉丝",
        "访问spam.com领取",
        "SHOP.Example.xyz",
        "tg://resolve?domain=x",
    ],
)
async def test_notes_cannot_bypass_group_rules(group: AppEnv, note: str):
    await configure(group, red_packet_members_can_send=True)
    async with async_session() as session:
        repo = ConfigRepository(session)
        await repo.set_settings("moderation:blocked_keywords", "买粉")
    assert not (await send(group, note=note)).success
    assert await scores(SENDER) == [100]
    assert (await send(group, note="祝大家 2.0 时代...happy!")).success


async def test_everyone_gets_one_share(group: AppEnv):
    assert (await send(group, ADMIN, total_points=30, shares=3)).success
    before = await total_score()
    results = [await claim(group, user_id) for user_id in (100, 100, 101, 102, 103)]
    await group.settle()

    assert [result.success for result in results] == [True, False, True, True, False]
    assert "已经抢过" in results[1].message
    assert "已经抢完" in results[4].message
    assert await total_score() == before + 30
    packet = await fetch(RedPacket)
    assert packet.status == GiveawayStatus.FINISHED
    assert (packet.claimed_count, packet.claimed_points) == (3, 30)
    records = [
        record
        for record in await fetch_all(ScoreRecord)
        if record.reason == ScoreReason.RED_PACKET
    ]
    assert sum(record.delta for record in records) == 30
    text, buttons = cards(group, "edit_message")[-1]
    assert "已抢完" in text
    assert "👑" in text
    assert buttons is None


async def test_double_click_reports_the_share(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    """两次点击同时进行时，后完成的那次也应告知抢到多少。"""
    assert (await send(group, ADMIN, shares=1)).success
    monkeypatch.setattr(
        RedPacketRepository, "find_claim", late := AsyncMock(side_effect=[None, None])
    )
    assert (await claim(group, 100)).success
    late.side_effect = [None, await fetch(RedPacketClaim, (1, 100))]
    assert "您已经抢过了，抢到 30 积分" in (await claim(group, 100)).message


async def test_expiry_returns_the_rest_once(group: AppEnv):
    assert (await send(group, ADMIN, is_random=False)).success
    assert (await claim(group, 100)).success
    for _ in range(2):
        await expire_red_packet(group.app, 1)
    await group.settle()

    assert await scores(ADMIN, 100) == [90, 110]
    assert (await fetch(RedPacket)).status == GiveawayStatus.EXPIRED
    assert "已经结束" in (await claim(group, 101)).message
    assert "积分已退回" in cards(group, "edit_message")[-1][0]


async def test_expired_packets_cannot_be_claimed_before_the_job_runs(group: AppEnv):
    assert (await send(group, ADMIN)).success
    async with async_session() as session:
        await session.execute(update(RedPacket).values(expires_at=utc_now()))
        await session.commit()
    assert not (await claim(group, 100)).success
    assert await scores(100) == [100]


async def test_system_packets_are_not_charged_or_refunded(group: AppEnv):
    assert (await send(group, ADMIN, is_system=True, is_random=False)).success
    assert (await claim(group, 100)).success
    assert (await close(group, ADMIN)).success
    assert await scores(ADMIN, 100) == [100, 110]
    assert "退回" not in cards(group, "edit_message")[-1][0]


async def test_only_sender_and_admins_can_close(group: AppEnv):
    await configure(group, red_packet_members_can_send=True)
    assert (await send(group)).success
    assert not (await close(group, 100)).success
    assert (await close(group, ADMIN)).success
    assert not (await close(group, SENDER)).success
    assert await scores(SENDER, ADMIN) == [100, 100]


async def test_failed_card_is_refunded(group: AppEnv, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        group.telegram,
        "send_message",
        AsyncMock(side_effect=ConnectionError),
        raising=False,
    )
    result = await send(group, ADMIN)
    assert not result.success
    assert "全部退回" in result.message
    assert await scores(ADMIN) == [100]
    assert (await fetch(RedPacket)).status == GiveawayStatus.CANCELLED


@pytest.mark.parametrize(
    ("state", "reason"), [("left", "加入群组"), ("muted", "禁言"), ("offline", "稍后")]
)
async def test_only_active_members_can_take_part(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch, state: str, reason: str
):
    assert (await send(group, ADMIN)).success
    assert await create(group)
    mute(monkeypatch, group, u100=state)
    assert reason in (await claim(group, 100)).message
    assert reason in (await join(group, 100)).message
    await configure(group, red_packet_members_can_send=True)
    assert reason in (await send(group, 100)).message
    assert await scores(100) == [100]
    assert (await fetch(Lottery)).entrant_count == 0


async def test_media_audience(group: AppEnv):
    server_id, _ = await group.add_media_server("emby")
    await group.add_account(100, server_id, "a")
    await group.add_account(101, server_id, "b", is_banned=True)
    assert (await send(group, ADMIN, audience="media")).success
    assert await create(group, audience="media")
    assert [(await claim(group, uid)).success for uid in (100, 101, 102)] == [
        True,
        False,
        False,
    ]
    assert [(await join(group, uid)).success for uid in (100, 101, 102)] == [
        True,
        False,
        False,
    ]


async def test_card_escapes_names_and_notes(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        group.telegram, "get_user_name", AsyncMock(return_value="[x](http://a.test)")
    )
    assert (await send(group, ADMIN, note="**大** `奖`")).success
    text = cards(group, "send_message")[0][0]
    assert "[x](http" not in text
    assert "**大**" not in text


async def test_restart_resumes_packets(group: AppEnv):
    assert (await send(group, ADMIN)).success
    assert (await send(group, ADMIN)).success
    async with async_session() as session:
        await session.execute(
            update(RedPacket).where(RedPacket.id == 2).values(message_id=None)
        )
        await session.commit()
    group.scheduler.jobs.clear()
    await recover_giveaways(group.app)
    await group.settle()
    assert list(group.scheduler.jobs) == ["red_packet_1"]
    assert [packet.status for packet in await fetch_all(RedPacket)] == [
        GiveawayStatus.ACTIVE,
        GiveawayStatus.CANCELLED,
    ]
    assert await scores(ADMIN) == [70]


async def test_card_updates_are_merged(group: AppEnv, monkeypatch: pytest.MonkeyPatch):
    assert (await send(group, ADMIN, total_points=80, shares=10)).success
    monkeypatch.setattr(common, "CARD_INTERVAL", 0.2)
    for user_id in MEMBERS:
        assert (await claim(group, user_id)).success
    await group.settle()
    updates = cards(group, "edit_message")
    assert len(updates) <= 4
    assert "已抢 10/10" in updates[-1][0]


async def test_group_buttons(group: AppEnv):
    assert (await send(group, ADMIN)).success
    assert await create(group)
    [packet, lottery] = [buttons[0][0] for _, buttons in cards(group, "send_message")]
    assert packet.type.data == b"red_packet:1"
    assert lottery.type.data == b"lottery:1"
    assert "抢到" in await click(red_packet_claim_handler, group, 100)
    assert "第 1 位" in await click(lottery_join_handler, group, 100)
    assert "不存在" in await click(red_packet_claim_handler, group, 100, 9)
    assert "不存在" in await click(lottery_join_handler, group, 100, 9)


# 抽奖

POINTS = {"kind": "points", "amount": 50, "quantity": 2}
CUSTOM = {"kind": "custom", "name": "实体礼物", "quantity": 1}


async def create(env: AppEnv, *prizes: dict[str, Any], **fields: Any) -> int:
    payload = LotteryCreateDto.model_validate(
        {
            "title": "新年抽奖",
            "draw_at": utc_now() + timedelta(hours=1),
            "prizes": prizes or (POINTS,),
        }
        | fields
    )
    async with async_session() as session:
        created = await LotteryService(env.app, session).create(ADMIN, payload)
    await env.settle()
    assert not isinstance(created, str), created
    return created.id


async def join(env: AppEnv, user_id: int, lottery_id: int = 1) -> Result:
    async with async_session() as session:
        return await LotteryService(env.app, session).join(lottery_id, user_id)


async def join_all(env: AppEnv) -> None:
    for user_id in MEMBERS:
        assert (await join(env, user_id)).success


async def draw(env: AppEnv) -> list[LotteryWinner]:
    await draw_lottery(env.app, 1)
    await env.settle()
    return await fetch_all(LotteryWinner)


async def test_draw_pays_each_winner_once(group: AppEnv, dms: Dms):
    await create(group, POINTS, CUSTOM)
    await join_all(group)
    assert "已经参加" in (await join(group, 100)).message
    winners = await draw(group)
    # 重复触发时不会再次抽取或发放
    await draw(group)
    assert len({winner.user_id for winner in winners}) == 3
    assert Counter(winner.status for winner in await fetch_all(LotteryWinner)) == {
        PrizeStatus.DELIVERED: 2,
        PrizeStatus.MANUAL: 1,
    }
    paid = {w.user_id for w in winners if w.status == PrizeStatus.DELIVERED}
    for user_id in MEMBERS:
        assert await scores(user_id) == [150 if user_id in paid else 100]
        assert len(dms.get(user_id, [])) == (user_id in {w.user_id for w in winners})
    assert "实体礼物" in dms[ADMIN][0]
    assert len(dms[ADMIN]) == 1

    announcements = cards(group, "send_message")[1:]
    assert len(announcements) == 1
    assert "3 人中奖" in announcements[0][0]
    text, buttons = cards(group, "edit_message")[-1]
    assert "已开奖：10 人参加，3 人中奖" in text
    assert buttons is None
    assert "来晚了" in (await join(group, SENDER)).message


async def test_draw_is_random(group: AppEnv, dms: Dms):
    first = Counter[int]()
    for lottery_id in range(1, 41):
        await create(group, {"kind": "points", "amount": 1, "quantity": 1})
        for user_id in MEMBERS[:3]:
            await join(group, user_id, lottery_id)
        await draw_lottery(group.app, lottery_id)
    await group.settle()
    first.update(winner.user_id for winner in await fetch_all(LotteryWinner))
    assert set(first) == set(MEMBERS[:3])


async def test_full_lottery_draws_immediately(group: AppEnv, dms: Dms):
    await create(group, max_entrants=2)
    assert (await join(group, 100)).success
    assert (await join(group, 101)).success
    assert not (await join(group, 102)).success
    await group.settle()
    assert (await fetch(Lottery)).status == GiveawayStatus.FINISHED
    assert await scores(100, 101, 102) == [150, 150, 100]


async def test_codes_are_only_sent_privately(
    group: AppEnv, dms: Dms, api: httpx2.AsyncClient
):
    server_id, _ = await group.add_media_server("emby", name="主服")
    await create(group, {"kind": "signup_code", "server_id": server_id, "quantity": 1})
    await join(group, 100)
    [winner] = await draw(group)
    [code] = await fetch_all(ActiveCode)
    assert (code.type, code.server_id) == ("signup", server_id)
    assert code.code in dms[100][0]
    assert code.code not in str(group.telegram.calls)

    path = f"/api/miniapp/lottery_prizes/{winner.id}/code"
    mine = await api.get(path, headers=login(100))
    assert mine.json()["code"] == code.code
    for user_id in (101, ADMIN):
        assert (await api.get(path, headers=login(user_id))).status_code == 400
    page = await api.get("/api/miniapp/lotteries", headers=login(100))
    assert page.json()["wins"][0]["has_code"] is True
    assert code.code not in page.text


async def test_account_prizes(group: AppEnv, dms: Dms):
    server_id, _ = await group.add_media_server("emby")
    for index, user_id in enumerate(MEMBERS[:2]):
        await group.add_account(user_id, server_id, f"m{index}")
    before = {user.id: user.expires_at for user in await fetch_all(MediaUser)}
    await create(
        group, {"kind": "extend", "amount": 7, "quantity": 5}, audience="media"
    )
    for user_id in MEMBERS[:2]:
        assert (await join(group, user_id)).success
    # 开奖前被停用的账号不再参与抽取
    async with async_session() as session:
        await session.execute(
            update(MediaUser).where(MediaUser.id == 101).values(is_banned=True)
        )
        await session.commit()
    [winner] = await draw(group)
    assert (winner.user_id, winner.status) == (100, PrizeStatus.DELIVERED)
    after = {user.id: user.expires_at for user in await fetch_all(MediaUser)}
    assert after[100] - before[100] == timedelta(days=7)
    assert after[101] == before[101]


async def test_leavers_cannot_win(
    group: AppEnv, dms: Dms, monkeypatch: pytest.MonkeyPatch
):
    await create(group, {"kind": "points", "amount": 1, "quantity": 9})
    await join_all(group)
    mute(monkeypatch, group, u100="left", u101="muted", u102="offline")
    winners = {winner.user_id for winner in await draw(group)}
    assert winners == set(MEMBERS) - {100, 101}


async def test_empty_lottery(group: AppEnv, dms: Dms):
    await create(group)
    assert await draw(group) == []
    assert "没有人参加" in cards(group, "edit_message")[-1][0]
    assert len(cards(group, "send_message")) == 1
    assert dms == {}


async def test_cancelled_lottery_is_not_drawn(group: AppEnv, dms: Dms):
    await create(group)
    await join(group, 100)
    async with async_session() as session:
        service = LotteryService(group.app, session)
        assert (await service.cancel(1)).success
        assert not (await service.cancel(1)).success
        assert not (await service.draw_now(1)).success
    assert await draw(group) == []
    assert not (await join(group, 101)).success
    assert "已取消" in cards(group, "edit_message")[-1][0]


async def test_restart_finishes_interrupted_draws(group: AppEnv, dms: Dms):
    """依次模拟四种中断：未到时间、抽取前、公布前、发放前。"""
    for _ in range(4):
        await create(group, {"kind": "points", "amount": 50, "quantity": 1}, CUSTOM)
    async with async_session() as session:
        prizes = {
            (prize.lottery_id, prize.kind): prize.id
            for prize in await session.scalars(select(LotteryPrize))
        }
        for lottery_id in range(1, 5):
            for user_id in (100, 101):
                session.add(
                    LotteryEntry(
                        lottery_id=lottery_id,
                        user_id=user_id,
                        name="n",
                        joined_at=utc_now(),
                    )
                )
        for lottery_id in (3, 4):
            for user_id, kind in ((100, "points"), (101, "custom")):
                session.add(
                    LotteryWinner(
                        lottery_id=lottery_id,
                        prize_id=prizes[lottery_id, kind],
                        user_id=user_id,
                        name="n",
                        status=PrizeStatus.PENDING,
                    )
                )
        for lottery_id, status in (
            (2, GiveawayStatus.DRAWING),
            (3, GiveawayStatus.DRAWING),
            (4, GiveawayStatus.FINISHED),
        ):
            await session.execute(
                update(Lottery).where(Lottery.id == lottery_id).values(status=status)
            )
        await session.commit()
    group.scheduler.jobs.clear()
    group.telegram.calls.clear()

    await recover_giveaways(group.app)
    await group.settle()

    assert list(group.scheduler.jobs) == ["lottery_1"]
    assert [lottery.status for lottery in await fetch_all(Lottery)] == [
        GiveawayStatus.ACTIVE,
        *[GiveawayStatus.FINISHED] * 3,
    ]
    assert len(cards(group, "send_message")) == 2
    winners = await fetch_all(LotteryWinner)
    assert Counter(winner.lottery_id for winner in winners) == {2: 2, 3: 2, 4: 2}
    assert Counter(winner.status for winner in winners) == {
        PrizeStatus.DELIVERED: 3,
        PrizeStatus.MANUAL: 3,
    }
    assert sum(await scores(100, 101)) == 200 + 150
    assert (await scores(100))[0] >= 200
    assert len(dms[100]) + len(dms[101]) == 6
    assert len(dms[ADMIN]) == 3


async def test_half_delivered_prizes_wait_for_an_admin(
    group: AppEnv, dms: Dms, api: httpx2.AsyncClient
):
    server_id, _ = await group.add_media_server("emby")
    await group.add_account(100, server_id, "m")
    await create(
        group, {"kind": "extend", "amount": 7, "quantity": 1}, audience="media"
    )
    await join(group, 100)
    [winner] = await draw(group)
    granted = (await fetch_all(MediaUser))[0].expires_at
    async with async_session() as session:
        await session.execute(
            update(LotteryWinner).values(status=PrizeStatus.DELIVERING)
        )
        await session.commit()
    await recover_giveaways(group.app)
    await group.settle()
    winner = await fetch(LotteryWinner, winner.id)
    assert (winner.status, winner.detail) == (PrizeStatus.FAILED, INTERRUPTED)
    assert "没有发放成功" in dms[ADMIN][-1], "要告诉发起者去核对"
    assert (await fetch_all(MediaUser))[0].expires_at == granted

    path = f"/api/miniapp/lottery_prizes/{winner.id}"
    refused = await api.post(f"{path}/retry", headers=login(100))
    assert refused.status_code == 403
    assert (await api.post(f"{path}/retry", headers=login(ADMIN))).status_code == 200
    assert (await fetch_all(MediaUser))[0].expires_at == granted + timedelta(days=7)
    # 已经发放的不能再次发放或改状态
    for action in ("retry", "delivered"):
        again = await api.post(f"{path}/{action}", headers=login(ADMIN))
        assert again.status_code == 400
    assert (await fetch_all(MediaUser))[0].expires_at == granted + timedelta(days=7)


async def test_one_failure_does_not_stop_the_others(
    group: AppEnv, dms: Dms, monkeypatch: pytest.MonkeyPatch
):
    await create(group, POINTS | {"quantity": 3})
    await join_all(group)
    pay = ScoreRepository.change
    broken: list[int] = []

    async def change(self: Any, user_id: int, *args: Any, **kwargs: Any) -> Any:
        if not broken or user_id in broken:
            broken.append(user_id)
            raise RuntimeError("database is locked")
        return await pay(self, user_id, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ScoreRepository, "change", change)
        winners = await draw(group)
    states = {winner.user_id: winner.status for winner in winners}
    [failed] = {*broken}
    assert states.pop(failed) == PrizeStatus.FAILED
    assert set(states.values()) == {PrizeStatus.DELIVERED}
    assert "没有发放成功" in dms[ADMIN][0]
    [winner_id] = [item.id for item in winners if item.user_id == failed]
    async with async_session() as session:
        assert (await LotteryService(group.app, session).retry_prize(winner_id)).success
    assert await scores(*states, failed) == [150] * 3


async def test_leftover_prizes_are_reported(group: AppEnv, dms: Dms):
    """没有人能领的奖品不会抽出，要让发起者知道，否则像是凭空消失。"""
    server_id, _ = await group.add_media_server("emby")
    await group.add_account(100, server_id, "m")
    extend = {"kind": "extend", "amount": 7, "quantity": 2}
    await create(group, extend, POINTS, audience="media")
    await join(group, 100)
    async with async_session() as session:
        await session.execute(update(ServerInstance).values(is_enabled=False))
        await session.commit()
    assert len(await draw(group)) <= 1
    [report] = dms[ADMIN]
    assert "没有抽出" in report
    assert "× 2" in report


async def test_failed_prize_is_reported(group: AppEnv, dms: Dms):
    server_id, _ = await group.add_media_server("emby")
    await create(group, {"kind": "renew_code", "server_id": server_id, "quantity": 1})
    await join(group, 100)
    async with async_session() as session:
        await session.execute(update(LotteryPrize).values(server_id=None))
        await session.commit()
    [winner] = await draw(group)
    assert winner.status == PrizeStatus.FAILED
    assert await fetch_all(ActiveCode) == []
    assert "没有发放成功" in dms[ADMIN][0]
    assert "管理员会尽快处理" in dms[100][0]
    async with async_session() as session:
        service = LotteryService(group.app, session)
        assert not (await service.retry_prize(winner.id)).success
        assert (await service.mark_delivered(winner.id)).success
        assert not (await service.retry_prize(winner.id)).success


@pytest.mark.parametrize(
    "changes",
    [
        {"prizes": []},
        {"prizes": [POINTS | {"amount": 0}]},
        {"prizes": [POINTS | {"quantity": 51}]},
        {"prizes": [POINTS | {"quantity": 30}, CUSTOM | {"quantity": 30}]},
        {"prizes": [CUSTOM | {"name": "  "}]},
        {"prizes": [{"kind": "signup_code", "quantity": 1}]},
        {"prizes": [{"kind": "extend", "amount": 7, "quantity": 1}]},
        {"title": " "},
        {"draw_at": "2026-01-01T00:00:00"},
    ],
)
async def test_invalid_lotteries_are_rejected(
    group: AppEnv, api: httpx2.AsyncClient, changes: dict[str, Any]
):
    payload = {
        "title": "抽奖",
        "draw_at": (utc_now() + timedelta(hours=1)).isoformat(),
        "prizes": [POINTS],
    } | changes
    path = "/api/miniapp/lotteries"
    response = await api.post(path, json=payload, headers=login(ADMIN))
    assert response.status_code == 422
    assert await fetch_all(Lottery) == []


async def test_lottery_permissions_and_refusals(
    group: AppEnv, api: httpx2.AsyncClient, dms: Dms
):
    path = "/api/miniapp/lotteries"
    payload = {
        "title": "抽奖",
        "draw_at": (utc_now() + timedelta(hours=1)).isoformat(),
        "prizes": [CUSTOM],
    }
    refused = await api.post(path, json=payload, headers=login(100))
    assert refused.status_code == 403
    async with async_session() as session:
        repo = ConfigRepository(session)
        await repo.set_settings(repo.KEY_ENABLE_TRAFFIC, "false")
    for changes in (
        {"draw_at": utc_now().isoformat()},
        {"draw_at": (utc_now() + timedelta(days=91)).isoformat()},
        {"prizes": [{"kind": "signup_code", "server_id": 99, "quantity": 1}]},
        {
            "prizes": [{"kind": "traffic", "amount": 100, "quantity": 1}],
            "audience": "media",
        },
    ):
        response = await api.post(path, json=payload | changes, headers=login(ADMIN))
        assert response.status_code == 400
    assert await fetch_all(Lottery) == []

    created = await api.post(path, json=payload, headers=login(ADMIN))
    assert created.status_code == 200
    await join(group, 100)
    for action in ("draw", "cancel"):
        response = await api.post(f"{path}/1/{action}", headers=login(100))
        assert response.status_code == 403
    assert (await api.post(f"{path}/1/draw", headers=login(ADMIN))).status_code == 200
    await group.settle()

    seen = (await api.get(f"{path}/1", headers=login(ADMIN))).json()
    assert seen["winners"][0]["status"] == PrizeStatus.MANUAL
    hidden = (await api.get(f"{path}/1", headers=login(101))).json()
    assert hidden["winners"][0]["status"] is None
    assert (await api.get(f"{path}/9", headers=login(101))).status_code == 404


async def test_red_packet_page(group: AppEnv, api: httpx2.AsyncClient):
    path = "/api/miniapp/red_packets"

    async def shows(user_id: int) -> bool:
        me = await api.get("/api/miniapp/me", headers=login(user_id))
        return me.json()["show_red_packets"]

    assert not await shows(SENDER)
    assert await shows(ADMIN)
    page = (await api.get(path, headers=login(SENDER))).json()
    assert "管理员" in page["refusal"]
    body = {"total_points": 30, "shares": 3, "is_random": False}
    refused = await api.post(path, json=body, headers=login(SENDER))
    assert refused.status_code == 400

    await configure(group, red_packet_members_can_send=True)
    assert await shows(SENDER)
    assert (await api.post(path, json=body, headers=login(SENDER))).status_code == 200
    invalid = await api.post(path, json=body | {"shares": 4}, headers=login(SENDER))
    assert invalid.status_code == 422
    await claim(group, 100)
    page = (await api.get(path, headers=login(SENDER))).json()
    assert (page["refusal"], page["score"], page["daily_left"]) == ("", 70, 70)
    [item] = page["items"]
    assert item["can_close"]
    assert item["claims"][0]["points"] == 10
    other = (await api.get(path, headers=login(100))).json()["items"][0]
    assert not other["can_close"]
    assert other["claims"][0]["is_me"]
    assert (await api.post(f"{path}/1/close", headers=login(100))).status_code == 400
    assert (await api.post(f"{path}/1/close", headers=login(SENDER))).status_code == 200
    assert await scores(SENDER) == [90]


async def test_first_start_keeps_member_packets_off(group: AppEnv):
    before = ConfigRepository.get_giveaway_config()
    async with async_session() as session:
        await ConfigRepository.load_all_to_cache(session)
    assert ConfigRepository.get_giveaway_config() == before
    assert not before.red_packet_members_can_send
    assert "只有管理员" in (await send(group)).message


async def test_settings_are_saved(group: AppEnv, api: httpx2.AsyncClient):
    path = "/api/settings/system"
    assert ConfigRepository.get_giveaway_config() == GiveawayConfigDto(
        red_packet_members_can_send=False,
        red_packet_daily_points=100,
        red_packet_min_shares=3,
        red_packet_expire_hours=24,
        giveaway_topic_id=0,
    )
    changed = GiveawayConfigDto(
        red_packet_members_can_send=True,
        red_packet_daily_points=0,
        red_packet_min_shares=5,
        red_packet_expire_hours=2,
        giveaway_topic_id=77,
    ).model_dump()
    refused = await api.post(f"{path}/giveaways", json=changed, headers=login(100))
    assert refused.status_code == 403
    saved = await api.post(f"{path}/giveaways", json=changed, headers=login(ADMIN))
    assert saved.status_code == 200, saved.text
    current = await api.get(path, headers=login(ADMIN))
    assert current.json()["giveaways"] == changed

    assert (await send(group, total_points=100, shares=5)).success
    packet = await fetch(RedPacket)
    assert packet.expires_at - packet.created_at == timedelta(hours=2)
    [sent] = [call for call in group.telegram.calls if call[0] == "send_message"]
    assert sent[2]["reply_to"] == 77


async def test_concurrent_clicks_on_every_database(deployment: Deployment):
    """同时点击时份数、积分与参加人数都不会超出，也不会少算。"""
    deployment.alembic("upgrade", "head")
    url = deployment.database_url or (
        f"sqlite+aiosqlite:///{deployment.directory / 'tellymeta.db'}"
    )
    engine = create_async_engine(url, poolclass=NullPool)
    async_session.configure(bind=engine)
    now = utc_now()
    try:
        async with async_session() as session:
            session.add_all(TelegramUser(id=uid, score=0) for uid in MEMBERS)
            session.add(TelegramUser(id=SENDER, score=100))
            await session.commit()

        def packet(points: int) -> RedPacket:
            return RedPacket(
                sender_id=SENDER,
                sender_name="s",
                is_system=False,
                is_random=True,
                audience=GiveawayAudience.ALL,
                note="n",
                total_points=points,
                shares=3,
                amounts_json=f"[1, 2, {points - 3}]",
                status=GiveawayStatus.ACTIVE,
                claimed_count=0,
                claimed_points=0,
                chat_id=1,
                created_at=now,
                expires_at=now + timedelta(hours=1),
            )

        async def add_packet() -> str | None:
            async with async_session() as session:
                return await RedPacketRepository(session).create(
                    packet(30), daily_limit=50, day_start=now - timedelta(hours=1)
                )

        # 同时发出多个红包也不能突破每日上限
        sent = await asyncio.gather(*(add_packet() for _ in range(4)))
        assert Counter(sent) == {None: 1, "limit": 3}

        async def grab(user_id: int) -> int | None:
            async with async_session() as session:
                return await RedPacketRepository(session).claim(1, user_id, "n")

        users = [*MEMBERS, *MEMBERS]
        grabbed = await asyncio.gather(*(grab(user_id) for user_id in users))
        assert sorted(points for points in grabbed if points) == [1, 2, 27]
        assert await total_score() == 100
        assert len(await fetch_all(RedPacketClaim)) == 3
        assert (await fetch(RedPacket)).status == GiveawayStatus.FINISHED

        async with async_session() as session:
            await LotteryRepository(session).create(
                Lottery(
                    creator_id=ADMIN,
                    title="t",
                    description="",
                    audience=GiveawayAudience.ALL,
                    draw_at=now + timedelta(hours=1),
                    max_entrants=5,
                    entrant_count=0,
                    status=GiveawayStatus.ACTIVE,
                    chat_id=1,
                    created_at=now,
                ),
                [LotteryPrize(kind=PrizeKind.POINTS, label="p", amount=1, quantity=1)],
            )

        async def enter(user_id: int) -> int | None:
            async with async_session() as session:
                return await LotteryRepository(session).join(1, user_id, "n")

        joined = await asyncio.gather(*(enter(user_id) for user_id in users))
        assert sorted(count for count in joined if count) == [1, 2, 3, 4, 5]
        assert len(await fetch_all(LotteryEntry)) == 5

        async with async_session() as session:
            repo = RedPacketRepository(session)
            assert await repo.create(packet(50), day_start=now) is None
        results = await asyncio.gather(
            *(grab_or_close(2, user_id) for user_id in (*MEMBERS, 0, 0))
        )
        assert results.count("closed") <= 1
        assert await total_score() == 100
    finally:
        await engine.dispose()


async def grab_or_close(packet_id: int, user_id: int) -> str:
    """成员领取；ID 为 0 时表示结束红包。"""
    async with async_session() as session:
        repo = RedPacketRepository(session)
        if user_id:
            await repo.claim(packet_id, user_id, "n")
            return "claimed"
        left = await repo.close(packet_id, GiveawayStatus.EXPIRED)
        return "late" if left is None else "closed"

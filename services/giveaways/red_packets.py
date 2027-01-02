"""群红包：发出、领取、到期退回与群里的卡片。"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Sequence
from datetime import timedelta

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import async_session
from core.job_store import schedule_once
from core.randomness import randint, shuffle
from core.telegram_message import TelegramMessage
from core.time_utils import format_local, local_day_start_utc, utc_now
from models.giveaways import (
    RedPacketClaimDto,
    RedPacketCreateDto,
    RedPacketDto,
    RedPacketsResponse,
)
from models.orm import GiveawayAudience, GiveawayStatus, RedPacket, RedPacketClaim
from repositories.config_repo import ConfigRepository
from repositories.red_packet_repo import RedPacketRepository
from repositories.telegram_repo import TelegramRepository
from services.behavior_watch import get_behavior_watch
from services.giveaways.common import (
    AUDIENCE_LABELS,
    Card,
    build_message_url,
    find_audience_refusal,
    get_card_updater,
    get_member_name,
    send_to_group,
    target_chat,
    target_topic,
)
from services.group_filter import current_rules
from services.group_members import find_member_refusal, find_reward_refusal
from services.result import Result

DEFAULT_NOTE = "恭喜发财，大吉大利"
CLAIM_CALLBACK = "red_packet"
_EXPIRE_JOB = "jobs.giveaways:expire_red_packet"
_LISTED_CLAIMS = 20
_LISTED_PACKETS = 20
# 祝福语由 Bot 发到群里，不能被用来绕过群规发广告
_LINK = re.compile(r"(?i)\w+://|@\w{3,}|[a-z0-9-]\.[a-z]{2,}(?![a-z0-9])")
_ENDED_LABELS = {
    GiveawayStatus.FINISHED: "已抢完",
    GiveawayStatus.EXPIRED: "已到期",
    GiveawayStatus.CANCELLED: "已提前结束",
}


def split_points(total: int, shares: int, *, is_random: bool) -> list[int]:
    """把积分分成若干份，每份至少 1 积分，合计等于总数。

    拼手气时，每份的期望都是平均数，最多约为剩余平均数的两倍。
    """
    if not is_random:
        return [total // shares] * shares
    amounts = []
    left = total
    for remaining in range(shares, 1, -1):
        highest = min(2 * left // remaining - 1, left - remaining + 1)
        amount = randint(1, max(1, highest))
        amounts.append(amount)
        left -= amount
    amounts.append(left)
    shuffle(amounts)
    return amounts


def _find_note_refusal(note: str) -> str | None:
    if _LINK.search(note):
        return "祝福语不能包含链接或用户名。"
    if current_rules().check(note, own_commands=(), bot_name=""):
        return "祝福语含有本群禁止的内容。"
    return None


class RedPacketService:
    """红包的业务入口。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.repo = RedPacketRepository(session)

    def _is_admin(self, user_id: int) -> bool:
        return user_id in self.app.state.admin_ids

    def _find_sender_refusal(self, user_id: int) -> str | None:
        if not ConfigRepository.is_points_enabled():
            return "积分功能已关闭，暂时不能发红包。"
        config = ConfigRepository.get_giveaway_config()
        if not self._is_admin(user_id) and not config.red_packet_members_can_send:
            return "目前只有管理员可以发红包。"
        return None

    async def send(self, user_id: int, payload: RedPacketCreateDto) -> Result:
        """发出红包：先扣除积分并保存，再发到群里；发送失败时全额退回。"""
        config = ConfigRepository.get_giveaway_config()
        is_admin = self._is_admin(user_id)
        refusal = self._find_sender_refusal(user_id)
        if refusal is None and not is_admin:
            if payload.is_system:
                refusal = "只有管理员可以发系统红包。"
            elif payload.shares < config.red_packet_min_shares:
                refusal = f"至少要分成 {config.red_packet_min_shares} 个红包。"
            else:
                refusal = _find_note_refusal(payload.note)
        refusal = refusal or await find_member_refusal(self.app, user_id)
        if refusal:
            return Result(False, refusal)

        await TelegramRepository(self.session).get_or_create(user_id)
        now = utc_now()
        packet = RedPacket(
            sender_id=user_id,
            sender_name=await get_member_name(self.app, user_id),
            is_system=payload.is_system,
            is_random=payload.is_random,
            audience=payload.audience,
            note=payload.note or DEFAULT_NOTE,
            total_points=payload.total_points,
            shares=payload.shares,
            amounts_json=json.dumps(
                split_points(
                    payload.total_points, payload.shares, is_random=payload.is_random
                )
            ),
            status=GiveawayStatus.ACTIVE,
            claimed_count=0,
            claimed_points=0,
            chat_id=target_chat(),
            topic_id=target_topic(),
            created_at=now,
            expires_at=now + timedelta(hours=config.red_packet_expire_hours),
        )
        daily_limit = 0 if is_admin else config.red_packet_daily_points
        failure = await self.repo.create(
            packet, daily_limit=daily_limit, day_start=local_day_start_utc(now)
        )
        if failure == "score":
            return Result(False, "积分不足，红包没有发出。")
        if failure == "limit":
            return Result(
                False, f"每人每天最多发出 {daily_limit} 积分，今天剩余的额度不够了。"
            )
        self._schedule_expiry(packet)

        message_id = await send_to_group(
            self.app,
            self._render(packet, []),
            chat_id=packet.chat_id,
            reply_to=packet.topic_id,
        )
        get_behavior_watch(self.app).mark_shown(f"red_packet:{packet.id}")
        if message_id is None:
            await self.repo.close(packet.id, GiveawayStatus.CANCELLED)
            refunded = "" if packet.is_system else "，积分已全部退回"
            return Result(False, f"红包没能发到群里{refunded}，请稍后重试。")
        await self.repo.set_message(packet.id, message_id)
        # 保存消息 ID 之前可能已有人抢到
        latest = await self.repo.get(packet.id)
        if latest and latest.claimed_count:
            self.refresh_card(packet.id)
        return Result(True, "红包已发到群里。")

    async def claim(self, packet_id: int, user_id: int) -> Result:
        """抢红包，返回显示给点击者的文字。"""
        clicked_at = time.monotonic()
        packet = await self.repo.get(packet_id)
        if packet is None:
            return Result(False, "这个红包已经不存在了。")
        if claimed := await self.repo.find_claim(packet_id, user_id):
            return Result(False, f"您已经抢过了，抢到 {claimed.points} 积分。")
        if packet.status == GiveawayStatus.ACTIVE:
            # 查询 Telegram 期间不占用数据库连接，否则很多人同时点击会占满连接池
            await self.session.commit()
            refusal = await find_reward_refusal(
                self.app, user_id
            ) or await find_audience_refusal(self.session, user_id, packet.audience)
            if refusal:
                return Result(False, refusal)
            await TelegramRepository(self.session).get_or_create(user_id)
            name = await get_member_name(self.app, user_id)
            points = await self.repo.claim(packet_id, user_id, name)
            if points is not None:
                self.refresh_card(packet_id)
                # 发送者知道红包何时出现，抢得快并不奇怪
                if user_id != packet.sender_id:
                    get_behavior_watch(self.app).note_claim(
                        f"red_packet:{packet_id}", user_id, clicked_at=clicked_at
                    )
                return Result(True, f"🎉 抢到 {points} 积分！")
        # 卡片可能还没来得及更新，顺便刷新，让按钮消失
        self.refresh_card(packet_id)
        # 连续点击时，另一次点击可能刚好抢到
        if claimed := await self.repo.find_claim(packet_id, user_id):
            return Result(False, f"您已经抢过了，抢到 {claimed.points} 积分。")
        latest = await self.repo.get(packet_id)
        if latest and latest.status == GiveawayStatus.FINISHED:
            return Result(False, "手慢了，红包已经抢完。")
        return Result(False, "这个红包已经结束。")

    async def close(self, packet_id: int, user_id: int) -> Result:
        """由发送者或管理员提前结束，没抢完的积分退回给发送者。"""
        packet = await self.repo.get(packet_id)
        if packet is None or not self._can_close(packet, user_id):
            return Result(False, "红包不存在，或者您不能结束这个红包。")
        left = await self.repo.close(packet_id, GiveawayStatus.CANCELLED)
        if left is None:
            return Result(False, "这个红包已经结束。")
        self.refresh_card(packet_id)
        refunded = "" if packet.is_system else f"，退回 {left} 积分"
        return Result(True, f"红包已提前结束{refunded}。")

    async def expire(self, packet_id: int) -> None:
        """到期后结束红包并退回没抢完的积分。"""
        if await self.repo.close(packet_id, GiveawayStatus.EXPIRED) is not None:
            self.refresh_card(packet_id)

    async def recover(self) -> None:
        """启动时重新登记到期任务；没能发到群里的红包立即退回。"""
        for packet in await self.repo.list_active():
            if packet.message_id is None:
                await self.repo.close(packet.id, GiveawayStatus.CANCELLED)
            else:
                self._schedule_expiry(packet)
                self.refresh_card(packet.id)

    async def is_visible_to(self, user_id: int) -> bool:
        """是否在小程序首页显示红包入口：能发红包，或有正在进行和与本人有关的红包。"""
        return self._find_sender_refusal(user_id) is None or bool(
            await self.repo.list_visible(user_id, limit=1)
        )

    async def get_page(self, user_id: int) -> RedPacketsResponse:
        """返回红包页的内容：能否发红包，以及与本人有关的红包。"""
        config = ConfigRepository.get_giveaway_config()
        is_admin = self._is_admin(user_id)
        user = await TelegramRepository(self.session).get_or_create(user_id)
        daily_left = None
        if config.red_packet_daily_points and not is_admin:
            sent = await self.repo.sum_sent_since(user_id, local_day_start_utc())
            daily_left = max(0, config.red_packet_daily_points - sent)
        packets = await self.repo.list_visible(user_id, limit=_LISTED_PACKETS)
        claims: dict[int, list[RedPacketClaim]] = {packet.id: [] for packet in packets}
        for claim in await self.repo.list_claims(list(claims)):
            claims[claim.packet_id].append(claim)
        return RedPacketsResponse(
            is_admin=is_admin,
            refusal=self._find_sender_refusal(user_id) or "",
            score=user.score,
            daily_left=daily_left,
            min_shares=1 if is_admin else config.red_packet_min_shares,
            expire_hours=config.red_packet_expire_hours,
            items=[
                self._to_dto(packet, claims[packet.id], user_id) for packet in packets
            ],
        )

    def refresh_card(self, packet_id: int) -> None:
        """安排更新群里的卡片。"""

        async def render() -> tuple[int, int, Card] | None:
            async with async_session() as session:
                repo = RedPacketRepository(session)
                packet = await repo.get(packet_id)
                if packet is None or packet.message_id is None:
                    return None
                claims = await repo.list_claims([packet_id])
                return packet.chat_id, packet.message_id, self._render(packet, claims)

        get_card_updater(self.app).request(f"red_packet:{packet_id}", render)

    def _can_close(self, packet: RedPacket, user_id: int) -> bool:
        return packet.sender_id == user_id or self._is_admin(user_id)

    def _schedule_expiry(self, packet: RedPacket) -> None:
        schedule_once(
            self.app,
            f"red_packet_{packet.id}",
            _EXPIRE_JOB,
            packet.expires_at,
            packet.id,
        )

    def _to_dto(
        self, packet: RedPacket, claims: Sequence[RedPacketClaim], user_id: int
    ) -> RedPacketDto:
        is_active = packet.status == GiveawayStatus.ACTIVE
        return RedPacketDto(
            id=packet.id,
            sender_name=packet.sender_name,
            is_system=packet.is_system,
            is_random=packet.is_random,
            audience=GiveawayAudience(packet.audience),
            note=packet.note,
            status=GiveawayStatus(packet.status),
            total_points=packet.total_points,
            shares=packet.shares,
            claimed_count=packet.claimed_count,
            claimed_points=packet.claimed_points,
            can_close=is_active and self._can_close(packet, user_id),
            message_url=build_message_url(packet.chat_id, packet.message_id),
            created_at=packet.created_at,
            expires_at=packet.expires_at,
            claims=[
                RedPacketClaimDto(
                    name=claim.name,
                    points=claim.points,
                    is_me=claim.user_id == user_id,
                    claimed_at=claim.claimed_at,
                )
                for claim in claims
            ],
        )

    @staticmethod
    def _render(packet: RedPacket, claims: Sequence[RedPacketClaim]) -> Card:
        """生成群里的卡片。"""
        status = GiveawayStatus(packet.status)
        kind = "拼手气" if packet.is_random else "平均分"
        lines = [
            TelegramMessage.render_markdown(t"🧧 **{packet.sender_name} 的红包**"),
            TelegramMessage.escape_markdown(packet.note),
            "",
            f"{packet.total_points} 积分 · {packet.shares} 个 · {kind}",
        ]
        if packet.audience != GiveawayAudience.ALL:
            label = AUDIENCE_LABELS[GiveawayAudience(packet.audience)]
            lines.append(f"仅限{label}")
        if claims:
            # 抢完后才能确定谁的手气最好
            best = (
                max(claim.points for claim in claims)
                if packet.is_random
                and status == GiveawayStatus.FINISHED
                and packet.shares > 1
                else None
            )
            lines += ["", f"已抢 {packet.claimed_count}/{packet.shares}："]
            for claim in claims[:_LISTED_CLAIMS]:
                name = TelegramMessage.escape_markdown(claim.name)
                crown = " 👑" if claim.points == best else ""
                lines.append(f"{name} {claim.points}{crown}")
            if len(claims) > _LISTED_CLAIMS:
                lines.append(f"等 {len(claims)} 人")
        lines.append("")
        if status == GiveawayStatus.ACTIVE:
            lines.append(f"{format_local(packet.expires_at, '%m-%d %H:%M')} 前有效")
            left = packet.shares - packet.claimed_count
            button = (f"抢红包（剩 {left} 个）", f"{CLAIM_CALLBACK}:{packet.id}")
            return Card("\n".join(lines), button)
        is_refunded = status != GiveawayStatus.FINISHED and not packet.is_system
        lines.append(
            f"{_ENDED_LABELS[status]}{'，没抢完的积分已退回' if is_refunded else ''}"
        )
        return Card("\n".join(lines))

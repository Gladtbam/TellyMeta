"""红包的发出、领取与退回；余额变动与红包状态始终在同一事务中提交。"""

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Literal

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.orm import GiveawayStatus, RedPacket, RedPacketClaim, ScoreReason
from repositories.score_repo import ScoreRepository

_KEPT = (GiveawayStatus.ACTIVE, GiveawayStatus.FINISHED)


class RedPacketRepository:
    """红包与领取记录的读写。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.scores = ScoreRepository(session)

    async def get(self, packet_id: int) -> RedPacket | None:
        """按编号读取红包的最新状态。"""
        return await self.session.get(RedPacket, packet_id, populate_existing=True)

    async def create(
        self, packet: RedPacket, *, daily_limit: int = 0, day_start: datetime
    ) -> Literal["score", "limit"] | None:
        """保存红包；由成员出积分时一并扣除。

        Args:
            packet: 待保存的红包。
            daily_limit: 发送者每天最多发出的积分，0 表示不限。
            day_start: 当天零点。

        Returns:
            成功时返回 ``None``；积分不足返回 ``"score"``，超出每日上限返回 ``"limit"``。
        """
        if not packet.is_system:
            # 先扣分以锁定发送者的余额，同时发出的另一个红包要等这里提交后才能继续
            if not await self.scores.charge(
                packet.sender_id,
                packet.total_points,
                reason=ScoreReason.RED_PACKET_SEND,
                detail=packet.note,
            ):
                await self.session.rollback()
                return "score"
            if daily_limit:
                sent = await self.sum_sent_since(packet.sender_id, day_start)
                if sent + packet.total_points > daily_limit:
                    await self.session.rollback()
                    return "limit"
        self.session.add(packet)
        await self.session.commit()
        return None

    async def sum_sent_since(self, user_id: int, since: datetime) -> int:
        """统计成员用自己的积分发出的总数。

        发到群里后提前结束的也算全额，否则可以反复发出、结束来刷屏；没能发出的不算。
        """
        total = await self.session.scalar(
            select(
                func.sum(
                    case(
                        (
                            RedPacket.status.in_(_KEPT)
                            | RedPacket.message_id.is_not(None),
                            RedPacket.total_points,
                        ),
                        else_=RedPacket.claimed_points,
                    )
                )
            ).where(
                RedPacket.sender_id == user_id,
                RedPacket.is_system.is_(False),
                RedPacket.created_at >= since,
            )
        )
        return total or 0

    async def set_message(self, packet_id: int, message_id: int) -> None:
        """记录群里的卡片。"""
        await self.session.execute(
            update(RedPacket)
            .where(RedPacket.id == packet_id)
            .values(message_id=message_id)
        )
        await self.session.commit()

    async def find_claim(self, packet_id: int, user_id: int) -> RedPacketClaim | None:
        """查询成员在某个红包中抢到的积分。"""
        return await self.session.get(
            RedPacketClaim, (packet_id, user_id), populate_existing=True
        )

    async def claim(self, packet_id: int, user_id: int, name: str) -> int | None:
        """抢下一份并加到余额；已抢完、已结束或已抢过时返回 ``None``。"""
        now = utc_now()
        # 条件更新会锁定红包，同时点击的人依次取得不同的份数
        row = (
            await self.session.execute(
                update(RedPacket)
                .where(
                    RedPacket.id == packet_id,
                    RedPacket.status == GiveawayStatus.ACTIVE,
                    RedPacket.expires_at > now,
                    RedPacket.claimed_count < RedPacket.shares,
                )
                .values(claimed_count=RedPacket.claimed_count + 1)
                .returning(
                    RedPacket.claimed_count, RedPacket.shares, RedPacket.amounts_json
                )
                .execution_options(synchronize_session=False)
            )
        ).one_or_none()
        if row is None:
            await self.session.rollback()
            return None
        count, shares, amounts = row
        points = json.loads(amounts)[count - 1]
        self.session.add(
            RedPacketClaim(
                packet_id=packet_id,
                user_id=user_id,
                name=name,
                points=points,
                claimed_at=now,
            )
        )
        try:
            await self.session.flush()
        except IntegrityError:
            await self.session.rollback()
            return None
        is_last = count >= shares
        await self.session.execute(
            update(RedPacket)
            .where(RedPacket.id == packet_id)
            .values(
                claimed_points=RedPacket.claimed_points + points,
                **(
                    {"status": GiveawayStatus.FINISHED, "ended_at": now}
                    if is_last
                    else {}
                ),
            )
            .execution_options(synchronize_session=False)
        )
        await self.scores.change(user_id, points, reason=ScoreReason.RED_PACKET)
        await self.session.commit()
        return points

    async def close(self, packet_id: int, status: GiveawayStatus) -> int | None:
        """结束仍在进行的红包并退回没抢完的积分。

        Returns:
            没抢完的积分；红包早已结束时返回 ``None``。
        """
        row = (
            await self.session.execute(
                update(RedPacket)
                .where(
                    RedPacket.id == packet_id,
                    RedPacket.status == GiveawayStatus.ACTIVE,
                )
                .values(status=status, ended_at=utc_now())
                .returning(
                    RedPacket.sender_id,
                    RedPacket.is_system,
                    RedPacket.total_points - RedPacket.claimed_points,
                )
                .execution_options(synchronize_session=False)
            )
        ).one_or_none()
        if row is None:
            await self.session.rollback()
            return None
        sender_id, is_system, left = row
        if not is_system:
            await self.scores.change(
                sender_id, left, reason=ScoreReason.RED_PACKET_SEND
            )
        await self.session.commit()
        return left

    async def list_claims(self, packet_ids: Sequence[int]) -> Sequence[RedPacketClaim]:
        """按领取的先后返回记录。"""
        return (
            await self.session.scalars(
                select(RedPacketClaim)
                .where(RedPacketClaim.packet_id.in_(packet_ids))
                .order_by(RedPacketClaim.claimed_at, RedPacketClaim.user_id)
                .execution_options(populate_existing=True)
            )
        ).all()

    async def list_active(self) -> Sequence[RedPacket]:
        """返回仍在进行的红包。"""
        return (
            await self.session.scalars(
                select(RedPacket).where(RedPacket.status == GiveawayStatus.ACTIVE)
            )
        ).all()

    async def list_visible(self, user_id: int, *, limit: int) -> Sequence[RedPacket]:
        """返回正在进行的红包，以及本人发过或抢过的红包，最新的在前。"""
        claimed = select(RedPacketClaim.packet_id).where(
            RedPacketClaim.user_id == user_id
        )
        return (
            await self.session.scalars(
                select(RedPacket)
                .where(
                    or_(
                        RedPacket.status == GiveawayStatus.ACTIVE,
                        RedPacket.sender_id == user_id,
                        RedPacket.id.in_(claimed),
                    )
                )
                .order_by(RedPacket.id.desc())
                .limit(limit)
            )
        ).all()

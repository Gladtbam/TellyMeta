"""抽奖、参加者与中奖记录的读写。"""

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import exists, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.orm import (
    GiveawayStatus,
    Lottery,
    LotteryEntry,
    LotteryPrize,
    LotteryWinner,
    PrizeStatus,
)

_OPEN = (GiveawayStatus.ACTIVE, GiveawayStatus.DRAWING)


class Win(NamedTuple):
    """一份奖品及其所属的抽奖。"""

    winner: LotteryWinner
    prize: LotteryPrize
    lottery: Lottery


class LotteryRepository:
    """抽奖的读写。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, lottery_id: int) -> Lottery | None:
        """按编号读取抽奖的最新状态。"""
        return await self.session.get(Lottery, lottery_id, populate_existing=True)

    async def create(self, lottery: Lottery, prizes: Sequence[LotteryPrize]) -> int:
        """保存抽奖及其奖品，返回编号。"""
        self.session.add(lottery)
        await self.session.flush()
        for prize in prizes:
            prize.lottery_id = lottery.id
            self.session.add(prize)
            # 逐个写入，使编号的先后与奖品的顺序一致
            await self.session.flush()
        await self.session.commit()
        return lottery.id

    async def set_message(self, lottery_id: int, message_id: int) -> None:
        """记录群里的卡片。"""
        await self.session.execute(
            update(Lottery)
            .where(Lottery.id == lottery_id)
            .values(message_id=message_id)
        )
        await self.session.commit()

    async def has_entry(self, lottery_id: int, user_id: int) -> bool:
        """成员是否已参加。"""
        return bool(
            await self.session.scalar(
                select(
                    exists().where(
                        LotteryEntry.lottery_id == lottery_id,
                        LotteryEntry.user_id == user_id,
                    )
                )
            )
        )

    async def join(self, lottery_id: int, user_id: int, name: str) -> int | None:
        """登记参加，返回参加人数；已截止、已满员或已参加时返回 ``None``。"""
        now = utc_now()
        count = await self.session.scalar(
            update(Lottery)
            .where(
                Lottery.id == lottery_id,
                Lottery.status == GiveawayStatus.ACTIVE,
                Lottery.draw_at > now,
                or_(
                    Lottery.max_entrants == 0,
                    Lottery.entrant_count < Lottery.max_entrants,
                ),
            )
            .values(entrant_count=Lottery.entrant_count + 1)
            .returning(Lottery.entrant_count)
            .execution_options(synchronize_session=False)
        )
        if count is None:
            await self.session.rollback()
            return None
        self.session.add(
            LotteryEntry(
                lottery_id=lottery_id, user_id=user_id, name=name, joined_at=now
            )
        )
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            return None
        return count

    async def change_status(
        self,
        lottery_id: int,
        status: GiveawayStatus,
        *,
        expected: GiveawayStatus = GiveawayStatus.ACTIVE,
    ) -> bool:
        """状态与预期相符时更新，返回是否更新；由调用方提交。"""
        values: dict[str, Any] = {"status": status}
        if status not in _OPEN:
            values["ended_at"] = utc_now()
        return (
            await self.session.scalar(
                update(Lottery)
                .where(Lottery.id == lottery_id, Lottery.status == expected)
                .values(**values)
                .returning(Lottery.id)
                .execution_options(synchronize_session=False)
            )
        ) is not None

    async def list_prizes(self, lottery_ids: Collection[int]) -> Sequence[LotteryPrize]:
        """按填写的顺序返回奖品。"""
        return (
            await self.session.scalars(
                select(LotteryPrize)
                .where(LotteryPrize.lottery_id.in_(lottery_ids))
                .order_by(LotteryPrize.id)
            )
        ).all()

    async def list_entries(self, lottery_id: int) -> Sequence[LotteryEntry]:
        """返回全部参加者。"""
        return (
            await self.session.scalars(
                select(LotteryEntry).where(LotteryEntry.lottery_id == lottery_id)
            )
        ).all()

    async def list_joined(self, user_id: int, lottery_ids: Collection[int]) -> set[int]:
        """返回成员参加了其中哪些抽奖。"""
        return set(
            await self.session.scalars(
                select(LotteryEntry.lottery_id).where(
                    LotteryEntry.user_id == user_id,
                    LotteryEntry.lottery_id.in_(lottery_ids),
                )
            )
        )

    async def list_open(self) -> Sequence[Lottery]:
        """返回尚未开奖的抽奖。"""
        return (
            await self.session.scalars(select(Lottery).where(Lottery.status.in_(_OPEN)))
        ).all()

    async def list_recent(self, *, since: datetime, limit: int) -> Sequence[Lottery]:
        """返回尚未开奖与近期开奖的抽奖，尚未开奖的在前。"""
        return (
            await self.session.scalars(
                select(Lottery)
                .where(or_(Lottery.status.in_(_OPEN), Lottery.ended_at >= since))
                .order_by(Lottery.status.in_(_OPEN).desc(), Lottery.id.desc())
                .limit(limit)
            )
        ).all()

    async def has_any(self) -> bool:
        """是否发起过抽奖。"""
        return bool(await self.session.scalar(select(exists().where(Lottery.id > 0))))

    async def list_wins(
        self,
        *,
        lottery_id: int | None = None,
        user_id: int | None = None,
        winner_id: int | None = None,
        limit: int | None = None,
    ) -> list[Win]:
        """按条件返回中奖记录；指定成员时最新的在前，否则按奖品的顺序。"""
        statement = (
            select(LotteryWinner, LotteryPrize, Lottery)
            .join(LotteryPrize, LotteryPrize.id == LotteryWinner.prize_id)
            .join(Lottery, Lottery.id == LotteryWinner.lottery_id)
            .execution_options(populate_existing=True)
        )
        if lottery_id is not None:
            statement = statement.where(LotteryWinner.lottery_id == lottery_id)
        if winner_id is not None:
            statement = statement.where(LotteryWinner.id == winner_id)
        if user_id is not None:
            statement = statement.where(LotteryWinner.user_id == user_id)
            statement = statement.order_by(LotteryWinner.id.desc())
        else:
            statement = statement.order_by(LotteryWinner.prize_id, LotteryWinner.id)
        rows = await self.session.execute(statement.limit(limit))
        return [Win(*row) for row in rows]

    async def list_undelivered(self) -> Sequence[int]:
        """返回已开奖、但还有奖品没来得及发放的抽奖。"""
        return (
            await self.session.scalars(
                select(LotteryWinner.lottery_id)
                .join(Lottery, Lottery.id == LotteryWinner.lottery_id)
                .where(
                    Lottery.status == GiveawayStatus.FINISHED,
                    LotteryWinner.status == PrizeStatus.PENDING,
                )
                .distinct()
                .order_by(LotteryWinner.lottery_id)
            )
        ).all()

    async def fail_interrupted(self, detail: str) -> Sequence[int]:
        """把发放到一半时中断的奖品标为失败，返回每份奖品所属的抽奖。"""
        lottery_ids = (
            await self.session.scalars(
                update(LotteryWinner)
                .where(LotteryWinner.status == PrizeStatus.DELIVERING)
                .values(status=PrizeStatus.FAILED, detail=detail)
                .returning(LotteryWinner.lottery_id)
                .execution_options(synchronize_session=False)
            )
        ).all()
        await self.session.commit()
        return lottery_ids

    async def update_winner(
        self,
        winner_id: int,
        status: PrizeStatus,
        *,
        expected: Collection[PrizeStatus],
        detail: str = "",
        active_code_id: int | None = None,
    ) -> bool:
        """发放状态与预期相符时更新，返回是否更新；由调用方提交。"""
        return (
            await self.session.scalar(
                update(LotteryWinner)
                .where(
                    LotteryWinner.id == winner_id, LotteryWinner.status.in_(expected)
                )
                .values(
                    status=status, detail=detail[:256], active_code_id=active_code_id
                )
                .returning(LotteryWinner.id)
                .execution_options(synchronize_session=False)
            )
        ) is not None

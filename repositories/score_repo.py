from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, bindparam, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.orm import ScoreReason, ScoreRecord, TelegramUser

_DETAIL_MAX_LENGTH = 256


class ScoreRepository:
    """积分余额与明细的唯一写入口。

    余额变动与明细写入同一事务，由调用方提交或回滚，因此两者不会不一致。
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def change(
        self, user_id: int, change: int, *, reason: ScoreReason, detail: str = ""
    ) -> int | None:
        """增减积分，余额最低为 0。

        Returns:
            变动后的余额；用户不存在时返回 ``None``。
        """
        # 先以原值更新来锁定该行，读出的余额在提交前不会被并发的扣分或发分改动
        current = await self.session.scalar(
            update(TelegramUser)
            .where(TelegramUser.id == user_id)
            .values(score=TelegramUser.score)
            .returning(TelegramUser.score)
            .execution_options(synchronize_session=False)
        )
        if current is None:
            return None
        balance = max(0, current + change)
        await self.session.execute(
            update(TelegramUser)
            .where(TelegramUser.id == user_id)
            .values(score=balance)
            .execution_options(synchronize_session="fetch")
        )
        self._record(user_id, balance - current, balance, reason, detail)
        return balance

    async def charge(
        self, user_id: int, cost: int, *, reason: ScoreReason, detail: str = ""
    ) -> bool:
        """积分充足时扣除；不足或用户不存在时返回 ``False``，不产生写入。"""
        balance = await self.session.scalar(
            update(TelegramUser)
            .where(TelegramUser.id == user_id, TelegramUser.score >= cost)
            .values(score=TelegramUser.score - cost)
            .returning(TelegramUser.score)
            .execution_options(synchronize_session="fetch")
        )
        if balance is None:
            return False
        self._record(user_id, -cost, balance, reason, detail)
        return True

    async def add_many(
        self, changes: Mapping[int, int], *, reason: ScoreReason
    ) -> None:
        """批量增加积分，尚无记录的用户会一并创建。"""
        if not changes:
            return
        known = set(
            await self.session.scalars(
                select(TelegramUser.id).where(TelegramUser.id.in_(changes))
            )
        )
        self.session.add_all(
            TelegramUser(id=user_id, score=0) for user_id in changes.keys() - known
        )
        await self.session.flush()
        connection = await self.session.connection()
        await connection.execute(
            update(TelegramUser)
            .where(TelegramUser.id == bindparam("target_id"))
            .values(score=TelegramUser.score + bindparam("change")),
            [
                {"target_id": user_id, "change": change}
                for user_id, change in sorted(changes.items())
            ],
        )
        # 上一步已锁定这些行，此时读到的就是本次变动后的余额
        balances = await self.session.execute(
            select(TelegramUser.id, TelegramUser.score).where(
                TelegramUser.id.in_(changes)
            )
        )
        for user_id, balance in balances:
            self._record(user_id, changes[user_id], balance, reason, "")

    def _record(
        self, user_id: int, delta: int, balance: int, reason: ScoreReason, detail: str
    ) -> None:
        if delta == 0:
            return
        self.session.add(
            ScoreRecord(
                user_id=user_id,
                delta=delta,
                balance=balance,
                reason=reason,
                detail=detail.strip()[:_DETAIL_MAX_LENGTH],
            )
        )

    async def list_records(
        self, user_id: int, *, limit: int, before_id: int | None = None
    ) -> Sequence[ScoreRecord]:
        """按时间倒序返回明细；``before_id`` 用于继续读取更早的记录。"""
        stmt = select(ScoreRecord).where(ScoreRecord.user_id == user_id)
        if before_id is not None:
            stmt = stmt.where(ScoreRecord.id < before_id)
        return (
            await self.session.scalars(
                stmt.order_by(ScoreRecord.id.desc()).limit(limit)
            )
        ).all()

    async def delete_before(self, cutoff: datetime) -> int:
        """删除早于指定时间的明细并提交，返回删除条数。"""
        result = await self.session.execute(
            delete(ScoreRecord)
            .where(ScoreRecord.created_at < cutoff)
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        return cast("CursorResult[Any]", result).rowcount

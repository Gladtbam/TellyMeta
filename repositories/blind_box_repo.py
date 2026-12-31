"""盲盒记录的读写；状态只在与预期相符时改变，由此保证只打开一次、只退回一次。"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.orm import BlindBox, BoxStatus


class BlindBoxRepository:
    """盲盒记录的读写。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, box_id: int) -> BlindBox | None:
        """按编号读取盲盒的最新状态。"""
        return await self.session.get(BlindBox, box_id, populate_existing=True)

    async def add(self, box: BlindBox) -> None:
        """保存一个还没打开的盲盒。"""
        self.session.add(box)
        await self.session.commit()

    async def has_waiting(self, user_id: int, since: datetime) -> bool:
        """成员是否有还没打开的盲盒。"""
        return bool(
            await self.session.scalar(
                select(BlindBox.id)
                .where(
                    BlindBox.user_id == user_id,
                    BlindBox.status == BoxStatus.WAITING,
                    BlindBox.created_at > since,
                )
                .limit(1)
            )
        )

    async def count_opened(self, user_id: int, since: datetime) -> int:
        """统计成员打开的次数，不含已退回积分的。"""
        return (
            await self.session.scalar(
                select(func.count()).where(
                    BlindBox.user_id == user_id,
                    BlindBox.opened_at >= since,
                    BlindBox.status != BoxStatus.REFUNDED,
                )
            )
        ) or 0

    async def change(self, box_id: int, expected: BoxStatus, **values: Any) -> bool:
        """当前状态与预期相符时更新，返回是否更新；由调用方提交。"""
        return (
            await self.session.scalar(
                update(BlindBox)
                .where(BlindBox.id == box_id, BlindBox.status == expected)
                .values(**values)
                .returning(BlindBox.id)
                .execution_options(synchronize_session=False)
            )
        ) is not None

    async def set_message(self, box_id: int, message_id: int | None) -> None:
        """记录群里的卡片；卡片删除后清空。"""
        await self.session.execute(
            update(BlindBox)
            .where(BlindBox.id == box_id)
            .values(message_id=message_id)
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()

    async def discard(self, box_id: int) -> bool:
        """删除还没打开的盲盒；已经打开时不删除并返回 ``False``。"""
        deleted = await self.session.scalar(
            delete(BlindBox)
            .where(BlindBox.id == box_id, BlindBox.status == BoxStatus.WAITING)
            .returning(BlindBox.id)
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        return deleted is not None

    async def list_opened(self, user_id: int, limit: int) -> Sequence[BlindBox]:
        """按时间倒序返回成员打开过的盲盒。"""
        return (
            await self.session.scalars(
                select(BlindBox)
                .where(BlindBox.user_id == user_id, BlindBox.opened_at.is_not(None))
                .order_by(BlindBox.id.desc())
                .limit(limit)
            )
        ).all()

    async def list_failed(self, limit: int) -> Sequence[BlindBox]:
        """返回等待管理员核对的奖品，先发生的在前。"""
        return (
            await self.session.scalars(
                select(BlindBox)
                .where(BlindBox.status == BoxStatus.FAILED)
                .order_by(BlindBox.id)
                .limit(limit)
            )
        ).all()

    async def list_unfinished(self, since: datetime) -> Sequence[BlindBox]:
        """返回还没打开的，以及指定时间之后打开、群里还有卡片的盲盒。"""
        return (
            await self.session.scalars(
                select(BlindBox).where(
                    or_(
                        BlindBox.status == BoxStatus.WAITING,
                        BlindBox.message_id.is_not(None)
                        & (BlindBox.opened_at >= since),
                    )
                )
            )
        ).all()

    async def fail_interrupted(self, detail: str) -> int:
        """把发放到一半时中断的奖品标为失败，返回数量。"""
        ids = (
            await self.session.scalars(
                update(BlindBox)
                .where(BlindBox.status == BoxStatus.DELIVERING)
                .values(status=BoxStatus.FAILED, detail=detail)
                .returning(BlindBox.id)
                .execution_options(synchronize_session=False)
            )
        ).all()
        await self.session.commit()
        return len(ids)

"""成员疑似自动操作的迹象。"""

from datetime import datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.orm import BehaviorSign

# 超过该时长没有新迹象就不再保留
_MEMORY = timedelta(days=60)


class BehaviorRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, user_id: int, kind: str) -> BehaviorSign | None:
        """获取某人的一种迹象。"""
        return await self.session.get(BehaviorSign, (user_id, kind))

    async def save(
        self, user_id: int, kind: str, samples_json: str, alerted_at: datetime | None
    ) -> None:
        """保存迹象，并清理很久没有更新的记录。"""
        now = utc_now()
        await self.session.merge(
            BehaviorSign(
                user_id=user_id,
                kind=kind,
                samples_json=samples_json,
                updated_at=now,
                alerted_at=alerted_at,
            )
        )
        await self.session.execute(
            delete(BehaviorSign).where(BehaviorSign.updated_at < now - _MEMORY)
        )
        await self.session.commit()

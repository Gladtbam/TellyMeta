import json
from collections.abc import Sequence

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.orm import MediaIssue


class IssueRepository:
    """片源报错数据访问层"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, issue_id: int) -> MediaIssue | None:
        return await self.session.get(MediaIssue, issue_id, populate_existing=True)

    async def create(self, issue: MediaIssue) -> MediaIssue:
        self.session.add(issue)
        await self.session.commit()
        await self.session.refresh(issue)
        return issue

    async def count_open(self, user_id: int | None = None) -> int:
        """返回待处理的报错数量，可限定提交人。"""
        stmt = select(func.count()).where(MediaIssue.status == "open")
        if user_id is not None:
            stmt = stmt.where(MediaIssue.user_id == user_id)
        return await self.session.scalar(stmt) or 0

    async def list_by_user(self, user_id: int, limit: int) -> Sequence[MediaIssue]:
        """返回本人提交的报错，最新的在前。"""
        return (
            await self.session.scalars(
                select(MediaIssue)
                .where(MediaIssue.user_id == user_id)
                .order_by(MediaIssue.id.desc())
                .limit(limit)
            )
        ).all()

    async def list_by_state(self, *, is_open: bool, limit: int) -> Sequence[MediaIssue]:
        """返回待处理（最早提交的在前）或已处理（最近处理的在前）的报错。"""
        stmt = select(MediaIssue).limit(limit)
        if is_open:
            stmt = stmt.where(MediaIssue.status == "open").order_by(MediaIssue.id)
        else:
            stmt = stmt.where(MediaIssue.status != "open").order_by(
                MediaIssue.handled_at.desc()
            )
        return (await self.session.scalars(stmt)).all()

    async def record_cards(
        self, issue_id: int, cards: Sequence[tuple[int, int]]
    ) -> None:
        """记录已发给管理员的全部卡片。"""
        await self.session.execute(
            update(MediaIssue)
            .where(MediaIssue.id == issue_id)
            .values(cards_json=json.dumps(list(cards)))
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()

    async def close(
        self, issue_id: int, *, status: str, handler_name: str, reply: str
    ) -> bool:
        """处理待处理的报错；已被处理时返回 ``False``，因此并发处理只有一次生效。"""
        closed = await self.session.scalar(
            update(MediaIssue)
            .where(MediaIssue.id == issue_id, MediaIssue.status == "open")
            .values(
                status=status,
                handler_name=handler_name[:128],
                reply=reply,
                handled_at=utc_now(),
            )
            .returning(MediaIssue.id)
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        return closed is not None

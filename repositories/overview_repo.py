from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import ColumnElement, and_, case, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.orm import MediaUser, ServerInstance
from models.schemas import AccountState


def is_expired(now: datetime) -> ColumnElement[bool]:
    """账号是否已过期；绑定的服务器管理员账号长期有效。"""
    return and_(
        not_(MediaUser.is_admin_bound),
        or_(MediaUser.is_banned, MediaUser.expires_at <= now),
    )


def account_state(now: datetime) -> ColumnElement[AccountState]:
    """账号的主要状态；同时存在多种停用原因时，取需要优先处理的一种。"""
    return case(
        (MediaUser.security_locked_at.is_not(None), "security_locked"),
        (MediaUser.is_admin_suspended, "admin_suspended"),
        (is_expired(now), "expired"),
        (MediaUser.is_traffic_suspended, "traffic_suspended"),
        else_="active",
    )


class OverviewRepository:
    """运营概览所需的汇总查询"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def count_accounts(self, now: datetime) -> dict[str, int]:
        """按状态统计账号，同一账号只计入一种状态。"""
        states = select(account_state(now).label("state")).subquery()
        rows = await self.session.execute(
            select(states.c.state, func.count()).group_by(states.c.state)
        )
        return dict(rows.all())

    async def list_expiring(
        self, now: datetime, until: datetime, limit: int
    ) -> tuple[int, Sequence[tuple[MediaUser, str]]]:
        """返回期限内到期的账号总数，以及最早到期的若干账号与服务器名称。"""
        condition = and_(
            MediaUser.expires_at <= until,
            not_(MediaUser.is_admin_bound),
            not_(is_expired(now)),
        )
        total = await self.session.scalar(
            select(func.count()).select_from(MediaUser).where(condition)
        )
        rows = await self.session.execute(
            select(MediaUser, ServerInstance.name)
            .join(ServerInstance, ServerInstance.id == MediaUser.server_id)
            .where(condition)
            .order_by(MediaUser.expires_at, MediaUser.id)
            .limit(limit)
        )
        return total or 0, [(account, server_name) for account, server_name in rows]

    async def sum_by_server(self) -> dict[int, tuple[int, int]]:
        """返回各服务器的账号数与本周期流量合计。"""
        rows = await self.session.execute(
            select(
                MediaUser.server_id,
                func.count(),
                func.sum(MediaUser.cycle_traffic_bytes),
            ).group_by(MediaUser.server_id)
        )
        return {
            server_id: (count, int(traffic or 0)) for server_id, count, traffic in rows
        }

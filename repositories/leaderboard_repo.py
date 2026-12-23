"""榜单统计查询。"""

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, NamedTuple

from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.orm import GameAwardRecord, MediaUser, MediaWatchDaily, TelegramUser

Totals = Select[int, int]


class Ranking(NamedTuple):
    """榜单中的一个名次；数值相同的用户名次相同。"""

    user_id: int
    value: int
    rank: int


def _totals(
    user_id: Any, value: ColumnElement[Any], *conditions: ColumnElement[bool]
) -> Totals:
    """按用户汇总，只保留大于 0 的结果。"""
    return (
        select(user_id.label("user_id"), value.label("value"))
        .where(*conditions)
        .group_by(user_id)
        .having(value > 0)
    )


def points() -> Totals:
    """当前持有的积分。"""
    return _totals(TelegramUser.id, func.max(TelegramUser.score))


def checkin_total() -> Totals:
    """累计签到天数。"""
    return _totals(TelegramUser.id, func.max(TelegramUser.checkin_count))


def checkin_streak(since: datetime) -> Totals:
    """连续签到天数；``since`` 之后没有签到的视为已中断。"""
    return _totals(
        TelegramUser.id,
        func.max(TelegramUser.consecutive_checkin_count),
        TelegramUser.last_checkin >= since,
    )


def watch_time_total() -> Totals:
    """全部服务器的累计观看秒数。"""
    return _totals(MediaUser.id, func.sum(MediaUser.total_watch_time_seconds))


def watch_time_between(start: date, end: date) -> Totals:
    """``start`` 至 ``end``（含）期间全部服务器的观看秒数。"""
    return _totals(
        MediaWatchDaily.user_id,
        func.sum(MediaWatchDaily.watch_seconds),
        MediaWatchDaily.watch_date.between(start, end),
    )


def game_awards(since: datetime | None = None) -> Totals:
    """小游戏获奖次数；``since`` 为空时统计全部。"""
    conditions = () if since is None else (GameAwardRecord.created_at >= since,)
    return _totals(GameAwardRecord.user_id, func.count(GameAwardRecord.id), *conditions)


class LeaderboardRepository:
    """对上面的统计结果排名。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def top(self, totals: Totals, limit: int) -> tuple[list[Ranking], int]:
        """返回前 ``limit`` 名与上榜总人数。"""
        ranked = self._ranked(totals)
        rows = await self.session.execute(
            select(ranked).order_by(ranked.c.rank, ranked.c.user_id).limit(limit)
        )
        count = await self.session.scalar(select(func.count()).select_from(ranked))
        return self._rankings(rows.all()), int(count or 0)

    async def find(self, totals: Totals, user_id: int) -> Ranking | None:
        """返回指定用户的名次；未上榜时返回 ``None``。"""
        ranked = self._ranked(totals)
        rows = await self.session.execute(
            select(ranked).where(ranked.c.user_id == user_id)
        )
        return next(iter(self._rankings(rows.all())), None)

    @staticmethod
    def _ranked(totals: Totals) -> Any:
        source = totals.subquery()
        rank = func.rank().over(order_by=source.c.value.desc())
        return select(source.c.user_id, source.c.value, rank.label("rank")).subquery()

    @staticmethod
    def _rankings(rows: Sequence[Any]) -> list[Ranking]:
        # PostgreSQL 对 BIGINT 求和返回 Decimal
        return [Ranking(*(int(value) for value in row)) for row in rows]

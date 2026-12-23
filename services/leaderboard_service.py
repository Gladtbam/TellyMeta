"""榜单：积分、观看时长、签到与小游戏。"""

from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from telethon import Button

from core.config import get_settings
from core.time_utils import local_today, to_utc
from models.schemas import (
    LeaderboardBoard,
    LeaderboardDto,
    LeaderboardEntryDto,
    LeaderboardPeriod,
)
from repositories import leaderboard_repo as stats
from repositories.config_repo import ConfigRepository
from repositories.leaderboard_repo import LeaderboardRepository, Totals
from services.notification_renderer import (
    WatchTimeLeaderboardEntry,
    WatchTimeLeaderboardPayload,
)
from services.notification_service import resolve_tg_display_names

PAGE_SIZE = 20
REPORT_SIZE = 10
REPORT_DAYS = 7


def _day_start(day: date) -> datetime:
    """业务时区内某一天零点对应的 UTC 时间。"""
    return to_utc(datetime.combine(day, time.min))


def _period_start(period: LeaderboardPeriod, today: date) -> date | None:
    """本周（周一起）或本月的第一天；其他统计范围没有起始日期。"""
    if period == "week":
        return today - timedelta(days=today.weekday())
    if period == "month":
        return today.replace(day=1)
    return None


def _report_buttons() -> list[list[Any]] | None:
    """打开小程序榜单页的按钮；未配置小程序时返回 ``None``。"""
    settings = get_settings()
    bot_name = settings.telegram_bot_name.lstrip("@").strip()
    if not bot_name or not settings.telegram_webapp_url.strip():
        return None
    url = f"https://t.me/{bot_name}?startapp=leaderboard_watch_time"
    return [[Button.url("🏆 查看榜单", url)]]


class LeaderboardService:
    """生成小程序榜单页与群内观看时长榜。"""

    def __init__(self, app: Any, session: AsyncSession) -> None:
        self.app = app
        self.repo = LeaderboardRepository(session)
        self.config_repo = ConfigRepository(session)

    async def available_boards(self) -> list[LeaderboardBoard]:
        """小程序中开放的榜单；对应功能关闭时不展示其榜单。"""
        config = self.config_repo
        if not await config.is_leaderboards_enabled():
            return []
        boards: list[tuple[LeaderboardBoard, bool]] = [
            ("points", await config.is_points_enabled()),
            ("watch_time", await config.is_watch_time_leaderboard_enabled()),
            (
                "checkin",
                await config.is_points_feature_enabled(
                    ConfigRepository.KEY_ENABLE_POINTS_CHECKIN
                ),
            ),
            ("games", await config.is_chat_drop_games_enabled()),
        ]
        return [board for board, enabled in boards if enabled]

    async def get_board(
        self, board: LeaderboardBoard, period: LeaderboardPeriod, user_id: int
    ) -> LeaderboardDto | None:
        """返回榜单前列与当前用户的名次；榜单没有该统计范围时返回 ``None``。"""
        today = local_today()
        start = _period_start(period, today)
        totals = self._totals(board, period, start, today)
        if totals is None:
            return None
        top, participants = await self.repo.top(totals, PAGE_SIZE)
        mine = await self.repo.find(totals, user_id)
        names = await resolve_tg_display_names(self.app, [row.user_id for row in top])
        return LeaderboardDto(
            entries=[
                LeaderboardEntryDto(
                    rank=row.rank,
                    name=name,
                    value=row.value,
                    is_me=row.user_id == user_id,
                )
                for row, name in zip(top, names, strict=True)
            ],
            my_rank=mine.rank if mine else None,
            my_value=mine.value if mine else 0,
            participant_count=participants,
            start_date=start,
        )

    @staticmethod
    def _totals(
        board: LeaderboardBoard,
        period: LeaderboardPeriod,
        start: date | None,
        today: date,
    ) -> Totals | None:
        match board, period:
            case "points", "total":
                return stats.points()
            case "checkin", "total":
                return stats.checkin_total()
            case "checkin", "streak":
                return stats.checkin_streak(_day_start(today - timedelta(days=1)))
            case "watch_time", "total":
                return stats.watch_time_total()
            case "watch_time", _ if start:
                return stats.watch_time_between(start, today)
            case "games", "total":
                return stats.game_awards()
            case "games", _ if start:
                return stats.game_awards(_day_start(start))
        return None

    async def build_watch_time_report(self) -> WatchTimeLeaderboardPayload | None:
        """生成截至昨天的最近 7 天观看时长榜；未开启或没有数据时返回 ``None``。"""
        if not await self.config_repo.is_watch_time_leaderboard_enabled():
            return None
        end = local_today() - timedelta(days=1)
        start = end - timedelta(days=REPORT_DAYS - 1)
        top, participants = await self.repo.top(
            stats.watch_time_between(start, end), REPORT_SIZE
        )
        if not top:
            return None
        names = await resolve_tg_display_names(self.app, [row.user_id for row in top])
        page_open = await self.config_repo.is_leaderboards_enabled()
        return WatchTimeLeaderboardPayload(
            start=start,
            end=end,
            entries=[
                WatchTimeLeaderboardEntry(row.rank, row.user_id, name, row.value)
                for row, name in zip(top, names, strict=True)
            ],
            participant_count=participants,
            buttons=_report_buttons() if page_open else None,
        )

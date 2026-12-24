"""群内积分结算与榜单公布。"""

from __future__ import annotations

from loguru import logger

from core.app_context import get_current_app
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from jobs.registry import scheduled_job
from repositories.config_repo import ConfigRepository
from services.leaderboard_service import LeaderboardService
from services.notification_service import emit_notification_safely
from services.score_service import ScoreService, build_score_settlement_payload


@scheduled_job("cron", hour=23, minute=0, id="settle_scores", replace_existing=True)
async def settle_scores() -> None:
    """定时结算用户群聊发言积分，受总开关与群聊发言积分子开关共同控制。

    副作用：放行时按队列批量发放当日发言积分并通过统一通知管线播报榜单；关闭时清空待结算队列且静默。
    """
    app = get_current_app()

    async with async_session() as session:
        try:
            score_service = ScoreService(session, app.state.message_tracker)
            # 优先通过数据库/缓存统一校验，并在关闭时清理历史暂存计数以防日后误发
            if not await score_service.config_repo.is_points_feature_enabled(
                ConfigRepository.KEY_ENABLE_POINTS_CHAT
            ):
                app.state.message_tracker.message_counts.clear()
                return

            result = await score_service.settle_and_clear_scores()
            client: TelethonClientWarper | None = getattr(
                app.state, "telethon_client", None
            )
            payload = await build_score_settlement_payload(
                score_service,
                client,
                result,
                is_manual=False,
            )
            await emit_notification_safely(
                app,
                payload,
                source_key="score_settlement:daily",
                session=session,
            )

        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception("结算用户积分时出错: {}", e)
            await session.rollback()
            await session.close()


@scheduled_job(
    "cron",
    day_of_week=0,
    hour=10,
    minute=0,
    id="post_watch_time_leaderboard",
    replace_existing=True,
)
async def post_watch_time_leaderboard() -> None:
    """每周公布最近 7 天的观看时长榜；未开启或没有数据时不发送。"""
    app = get_current_app()

    async with async_session() as session:
        try:
            payload = await LeaderboardService(app, session).build_watch_time_report()
            if payload is not None:
                await emit_notification_safely(
                    app,
                    payload,
                    source_key="watch_time_leaderboard:weekly",
                    session=session,
                )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("发布观看时长榜时出错: {}", exc)

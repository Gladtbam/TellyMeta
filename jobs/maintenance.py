"""数据清理、备份与更新检查。"""

from __future__ import annotations

from datetime import timedelta

from loguru import logger

from core.app_context import get_current_app
from core.database import async_session
from core.time_utils import utc_now
from jobs.registry import scheduled_job
from repositories.alt_account_repo import AltAccountRepository
from repositories.cache_repo import ApiCacheRepository
from repositories.score_repo import ScoreRepository
from services.backup_service import BACKUP_DIR, backup_database
from services.notification_renderer import (
    DbBackupFailedPayload,
)
from services.notification_service import (
    cleanup_expired_notification_records,
    emit_notification_safely,
)
from services.request_service import RequestService
from services.trash_guides import check_for_updates

SCORE_RECORD_RETENTION = timedelta(days=365)


@scheduled_job("cron", hour=3, minute=0, id="cleanup_api_cache", replace_existing=True)
async def cleanup_api_cache_task() -> None:
    """清理过期的 API 缓存"""

    await ApiCacheRepository.cleanup_expired()


@scheduled_job(
    "cron",
    hour=3,
    minute=30,
    id="cleanup_notification_records",
    replace_existing=True,
)
async def cleanup_notification_records() -> None:
    """每日定时清理超过 30 天的站内兜底收件箱记录与运维告警日志。"""

    async with async_session() as session:
        try:
            inbox_deleted, ops_deleted = await cleanup_expired_notification_records(
                session
            )
            if inbox_deleted or ops_deleted:
                logger.info(
                    "已清理超过 30 天的历史通知记录: inbox={}, ops_alert={}",
                    inbox_deleted,
                    ops_deleted,
                )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("清理过期通知记录失败: {}", exc)
            await session.rollback()
        finally:
            await session.close()


@scheduled_job(
    "cron", hour=3, minute=45, id="cleanup_score_records", replace_existing=True
)
async def cleanup_score_records() -> None:
    """每日清理超过一年的积分明细。"""
    async with async_session() as session:
        deleted = await ScoreRepository(session).delete_before(
            utc_now() - SCORE_RECORD_RETENTION
        )
    if deleted:
        logger.info("已清理超过一年的积分明细 {} 条", deleted)


@scheduled_job(
    "cron", hour=3, minute=50, id="cleanup_login_devices", replace_existing=True
)
async def cleanup_login_devices() -> None:
    """每日清理太久没有出现的登录设备；关闭大小号检测后同样执行。"""
    async with async_session() as session:
        deleted = await AltAccountRepository(session).delete_expired()
    if deleted:
        logger.info("已清理过期的登录设备记录 {} 条", deleted)


@scheduled_job("cron", hour=4, minute=0, id="auto_backup_db", replace_existing=True)
async def auto_backup_db() -> None:
    """自动备份数据库，失败时发送运维告警。"""
    try:
        await backup_database()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.exception("自动备份数据库失败: {}", exc)
        await emit_notification_safely(
            None,
            DbBackupFailedPayload(
                backup_path=str(BACKUP_DIR),
                error_message=str(exc) or type(exc).__name__,
            ),
            source_key="db_backup_failed",
        )


@scheduled_job(
    "cron", hour=9, minute=30, id="check_trash_guides", replace_existing=True
)
async def check_trash_guides() -> None:
    """每日检查 TRaSH Guides 更新，有需要确认的改动时通知管理员。"""
    app = get_current_app()

    try:
        await check_for_updates(app)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.exception("检查 TRaSH Guides 更新失败: {}", exc)


@scheduled_job(
    "interval",
    hours=1,
    id="expire_pending_media_requests",
    replace_existing=True,
)
async def expire_pending_media_requests() -> None:
    """定时清理超过 7 天未审批的求片请求并释放全部预留积分"""
    app = get_current_app()

    async with async_session() as session:
        try:
            service = RequestService(app, session)
            expired_count = await service.expire_pending_requests()
            if expired_count > 0:
                logger.info("本次自动取消超时求片数量: {}", expired_count)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception("清理超时求片任务出错: {}", e)
            await session.rollback()
        finally:
            await session.close()

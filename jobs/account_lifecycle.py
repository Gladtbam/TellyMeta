"""单个媒体账号到期、封禁、删除与流量重置的定时任务，由 ``services.job_schedule`` 登记。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from loguru import logger

from core.database import async_session
from core.time_utils import utc_now
from services.account_service import AccountService
from services.notification_renderer import (
    LifecycleRetryAlertPayload,
    StartupCalibrationSummaryPayload,
)
from services.notification_service import emit_notification_safely

if TYPE_CHECKING:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from fastapi import FastAPI

from core.app_context import get_current_app
from services.job_schedule import (
    add_or_replace_date_job,
    expiry_ban_job_id,
    grace_delete_job_id,
    pre_expiry_check_job_id,
    traffic_unsuspend_job_id,
)


def _schedule_transient_retry(
    scheduler: AsyncIOScheduler | Any | None,
    func: Callable[[int, int], Any],
    job_id: str,
    user_id: int,
    server_id: int,
    *,
    delay_minutes: int = 15,
) -> None:
    """外部媒体服暂时不可用时为单次生命周期任务安排短期延迟重试。"""
    if scheduler is None:
        return
    add_or_replace_date_job(
        scheduler,
        func,
        run_date=utc_now() + timedelta(minutes=delay_minutes),
        args=[user_id, server_id],
        job_id=job_id,
    )


async def _execute_account_lifecycle_job(
    *,
    user_id: int,
    server_id: int,
    action_label: str,
    runner: Callable[[Any], Awaitable[str | bool]],
    retry_func: Callable[[int, int], Any] | None = None,
    retry_job_id: str | None = None,
    retry_outcome: str = "retryable_error",
) -> None:
    """统一执行单账号生命周期异步任务会话打开、异常回滚与短期重试调度模板。

    Args:
        user_id: Telegram 用户 ID。
        server_id: 目标媒体服务器 ID。
        action_label: 用于错误日志识别的任务中文名称。
        runner: 接收 ``AccountService`` 实例并返回状态字符串/布尔值的异步回调。
        retry_func: 返回可重试状态时需要调度重试的顶层任务函数。
        retry_job_id: 重试任务 ID。
        retry_outcome: 触发延迟重试的返回值标识。
    """
    app = get_current_app()

    async with async_session() as session:
        try:
            account_service = AccountService(app, session)
            outcome = await runner(account_service)
            if (
                retry_func is not None
                and retry_job_id is not None
                and outcome == retry_outcome
            ):
                _schedule_transient_retry(
                    getattr(app.state, "scheduler", None),
                    retry_func,
                    retry_job_id,
                    user_id,
                    server_id,
                )
                srv = await account_service.server_repo.get_by_id(server_id)
                mu = await account_service.media_repo.get_by_id(user_id, server_id)
                server_name = srv.name if srv is not None else f"Server-{server_id}"
                media_name = mu.media_name if mu is not None else str(user_id)
                await emit_notification_safely(
                    app,
                    LifecycleRetryAlertPayload(
                        server_name=server_name,
                        media_name=media_name,
                        user_id=user_id,
                        job_kind=action_label,
                        retry_count=1,
                        error_message=(
                            f"外部媒体服务器暂不可用，已安排延迟重试（任务 ID: {retry_job_id}）"
                        ),
                    ),
                    server_id=server_id,
                    source_key=f"lifecycle_retry:{server_id}:{user_id}:{action_label}",
                    session=session,
                )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception(
                "执行{}单次任务失败: user_id={}, server_id={}, err={}",
                action_label,
                user_id,
                server_id,
                exc,
            )
            await session.rollback()
        finally:
            await session.close()


async def run_account_traffic_reset(user_id: int, server_id: int) -> None:
    """顶层可序列化单次任务：按锚定自然月准点重置媒体账号当期基础流量并自调度下一次重置。

    若重置后解除外部媒体服超流停用失败（可重试通信错误），保留已推进的下月重置时间，
    并额外调度 ``traffic_unsuspend`` 短期重试解封。

    Args:
        user_id: Telegram 用户 ID。
        server_id: 媒体服务器 ID。
    """
    await _execute_account_lifecycle_job(
        user_id=user_id,
        server_id=server_id,
        action_label="账期重置",
        runner=lambda svc: svc.reset_account_traffic_cycle(user_id, server_id),
        retry_func=run_account_traffic_unsuspend,
        retry_job_id=traffic_unsuspend_job_id(user_id, server_id),
        retry_outcome="retry_unsuspend",
    )


async def run_account_traffic_unsuspend(user_id: int, server_id: int) -> None:
    """顶层可序列化单次任务：短期重试账期重置后未能及时解除的外部超流停用状态。

    Args:
        user_id: Telegram 用户 ID。
        server_id: 媒体服务器 ID。
    """
    await _execute_account_lifecycle_job(
        user_id=user_id,
        server_id=server_id,
        action_label="超流停用解封重试",
        runner=lambda svc: svc.release_account_traffic_suspension(user_id, server_id),
        retry_func=run_account_traffic_unsuspend,
        retry_job_id=traffic_unsuspend_job_id(user_id, server_id),
    )


async def run_account_pre_expiry_check(user_id: int, server_id: int) -> None:
    """顶层可序列化单次任务：临近到期节点发送续期提醒与当前条件状态。

    Args:
        user_id: Telegram 用户 ID。
        server_id: 媒体服务器 ID。
    """
    await _execute_account_lifecycle_job(
        user_id=user_id,
        server_id=server_id,
        action_label="临近到期检查",
        runner=lambda svc: svc.process_pre_expiry_check(user_id, server_id),
        retry_func=run_account_pre_expiry_check,
        retry_job_id=pre_expiry_check_job_id(user_id, server_id),
    )


async def run_account_expiry_ban(user_id: int, server_id: int) -> None:
    """顶层可序列化单次任务：到期准点复核自动续期条件，未续期则执行过期封禁并调度宽限删号。

    Args:
        user_id: Telegram 用户 ID。
        server_id: 媒体服务器 ID。
    """
    await _execute_account_lifecycle_job(
        user_id=user_id,
        server_id=server_id,
        action_label="到期封禁",
        runner=lambda svc: svc.ban_expired_account(user_id, server_id),
        retry_func=run_account_expiry_ban,
        retry_job_id=expiry_ban_job_id(user_id, server_id),
    )


async def run_account_grace_delete_reminder(user_id: int, server_id: int) -> None:
    """顶层可序列化单次任务：在宽限期删号前 24 小时发送最终清理预警。

    Args:
        user_id: Telegram 用户 ID。
        server_id: 媒体服务器 ID。
    """
    await _execute_account_lifecycle_job(
        user_id=user_id,
        server_id=server_id,
        action_label="删号前24h提醒",
        runner=lambda svc: svc.process_grace_delete_reminder(user_id, server_id),
    )


async def run_account_grace_delete(user_id: int, server_id: int) -> None:
    """顶层可序列化单次任务：宽限期结束准点删除已过期封禁的媒体账号。

    Args:
        user_id: Telegram 用户 ID。
        server_id: 媒体服务器 ID。
    """
    await _execute_account_lifecycle_job(
        user_id=user_id,
        server_id=server_id,
        action_label="宽限删号",
        runner=lambda svc: svc.delete_expired_banned_account(user_id, server_id),
        retry_func=run_account_grace_delete,
        retry_job_id=grace_delete_job_id(user_id, server_id),
    )


async def recover_and_calibrate_account_lifecycles(app: FastAPI) -> dict[str, int]:
    """应用启动恢复校准全部媒体账号生命周期调度节点并补救停机遗漏状态。

    包括为存量老账号平滑回填锚定周期与缺省 ``delete_at``、清理残留孤立任务、
    补跑停机错过的账期重置/到期自动续期与封禁/宽限删号，并补全所有未来单次节点任务。

    Args:
        app: FastAPI 应用实例。

    Returns:
        包含各类校准计数统计的字典；发生异常时返回空字典。
    """

    async with async_session() as session:
        try:
            account_service = AccountService(app, session)
            summary = await account_service.calibrate_account_lifecycles()
            logger.info("媒体账号生命周期调度校准完成: {}", summary)
            # 含回填与孤立任务清理在内的任意实际变更均发一次启动校准摘要
            if any(
                summary.get(k, 0) > 0
                for k in (
                    "resets",
                    "unsuspended",
                    "auto_renewed",
                    "banned",
                    "deleted",
                    "backfilled_anchors",
                    "backfilled_delete_at",
                    "orphan_jobs_removed",
                )
            ):
                details: list[str] = []
                if summary.get("auto_renewed", 0) > 0:
                    details.append(f"补跑到期自动续期: {summary['auto_renewed']}")
                if summary.get("unsuspended", 0) > 0:
                    details.append(f"补跑解除超流停用: {summary['unsuspended']}")
                if summary.get("orphan_jobs_removed", 0) > 0:
                    details.append(
                        f"清理孤立调度任务: {summary['orphan_jobs_removed']}"
                    )
                total_accounts = summary.get("calibrated", 0) + summary.get(
                    "deleted", 0
                )
                await emit_notification_safely(
                    app,
                    StartupCalibrationSummaryPayload(
                        total_accounts=total_accounts,
                        backfilled_count=(
                            summary.get("backfilled_anchors", 0)
                            + summary.get("backfilled_delete_at", 0)
                        ),
                        reset_count=summary.get("resets", 0),
                        banned_count=summary.get("banned", 0),
                        deleted_count=summary.get("deleted", 0),
                        rescheduled_count=summary.get("calibrated", 0),
                        details=details,
                    ),
                    session=session,
                )
            return summary
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("启动恢复校准媒体账号生命周期调度失败: {}", exc)
            await session.rollback()
            return {}
        finally:
            await session.close()

"""媒体账号的定期巡检，补上单次任务遗漏的处理。"""

from __future__ import annotations

from loguru import logger
from telethon.errors import FloodWaitError, RPCError

from core.app_context import get_current_app
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from jobs.registry import scheduled_job
from repositories.config_repo import ConfigRepository
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.account_service import AccountService
from services.job_schedule import schedule_account_lifecycle_jobs
from services.notification_renderer import (
    CleanupInactiveSummaryPayload,
    NsfwRevokeRetryAlertPayload,
    OrphanSessionsSummaryPayload,
)
from services.notification_service import emit_notification_safely
from services.security_lock_service import enforce_pending_security_locks
from services.user_service import UserService
from services.watch_time_service import WatchTimeService


@scheduled_job("cron", hour=0, minute=15, id="ban_expired_users", replace_existing=True)
async def ban_expired_users() -> None:
    """每日兜底巡检：封禁漏网过期媒体账号（降级保留，主路径由每账号 expiry_ban 准点驱动）

    检查所有过期媒体账号的订阅状态，封禁前先复核是否已开启自动续期并满足服务器准许条件；
    未满足或未开启时，在账号串行锁内二次核验最新到期状态，随后先在媒体服务器上禁用已过期账号，
    再标记本地封禁状态、设置宽限期删除时间并补全 grace_delete 调度。
    """
    app = get_current_app()

    async with async_session() as session:
        try:
            media_repo = MediaRepository(session)
            account_service = AccountService(app, session)
            scheduler = getattr(app.state, "scheduler", None)

            # 兼容历史数据：为已封禁但未设置删除时间的过期账户补全删除时间，仅对已启用服务器补调度删号任务
            backfilled = await media_repo.backfill_missing_delete_at()
            if backfilled > 0 and scheduler is not None:
                banned_rows = await media_repo.find_banned_with_delete_at(
                    enabled_servers_only=True
                )
                for row in banned_rows:
                    schedule_account_lifecycle_jobs(scheduler, row)

            users = await media_repo.find_expired_for_ban()
            if not users:
                logger.info("没有需要封禁的媒体账号。")
                return
            target_accounts = [(int(u.id), int(u.server_id)) for u in users]
            # 释放列表扫描的只读快照，保证每个账号进入锁后都能读取到最新并发提交
            await media_repo.end_clean_read_tx()

            for user_id, server_id in target_accounts:
                await account_service.ban_expired_account(user_id, server_id)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception("封禁过期媒体账号时出错: {}", e)
            await session.rollback()
        finally:
            await session.close()


# 主路径已由每账号单次 add_job（expiry_ban）精准驱动，
# 本任务降级保留为停机/异常恢复后的每日兜底自动续期巡检（遵循 ADR-0003）
@scheduled_job(
    "cron",
    hour=0,
    minute=10,
    id="auto_renew_watch_time_users",
    replace_existing=True,
)
async def auto_renew_watch_time_users() -> None:
    """每日兜底巡检：补查已到达有效期且开启自动续期的媒体账号并按服务器准许条件自动续期"""
    app = get_current_app()

    async with async_session() as session:
        try:
            account_service = AccountService(app, session)
            renewed_count = await account_service.process_auto_renewals()
            if renewed_count > 0:
                logger.info("本次兜底自动续期完成账号数: {}", renewed_count)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception("执行兜底自动续期任务时出错: {}", e)
            await session.rollback()
        finally:
            await session.close()


@scheduled_job(
    "cron", hour=0, minute=30, id="delete_expired_banned_users", replace_existing=True
)
async def delete_expired_banned_users() -> None:
    """每日兜底巡检：删除宽限期届满仍未续期的已过期封禁媒体账号（主路径由 grace_delete 驱动）

    对到期满宽限期仍未续期的媒体账号，先删除媒体服务器账户，确认已删除或已不存在后再移除本地记录。
    """
    app = get_current_app()

    async with async_session() as session:
        try:
            media_repo = MediaRepository(session)
            account_service = AccountService(app, session)

            users = await media_repo.find_ban()
            if not users:
                logger.info("没有需要删除的已过期封禁媒体账号。")
                return

            target_pairs = [(int(u.id), int(u.server_id)) for u in users]
            await media_repo.end_clean_read_tx()
            for uid, sid in target_pairs:
                await account_service.delete_expired_banned_account(uid, sid)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception("删除已过期封禁媒体账号时出错: {}", e)
            await session.rollback()
        finally:
            await session.close()


@scheduled_job(
    "cron",
    hour=0,
    minute=5,
    id="reconcile_missed_traffic_resets",
    replace_existing=True,
)
async def reconcile_missed_traffic_resets() -> None:
    """每日兜底巡检：补充遗漏的月度账期流量重置、释放残余超流停用并校验生命周期调度任务"""
    app = get_current_app()

    async with async_session() as session:
        try:
            account_service = AccountService(app, session)
            healed = await account_service.reconcile_missed_traffic_resets()
            if healed > 0:
                logger.info("兜底巡检完成遗漏账期重置或超流释放账号数: {}", healed)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("执行兜底账期重置巡检任务时出错: {}", exc)
            await session.rollback()
        finally:
            await session.close()


@scheduled_job(
    "cron",
    hour=2,
    minute=0,
    id="cleanup_orphan_playback_sessions",
    replace_existing=True,
)
async def cleanup_orphan_playback_sessions() -> None:
    """每日兜底巡检：核对媒体服务器 ``/Sessions`` 并截断清理异常长期挂起的孤立播放会话"""
    app = get_current_app()

    async with async_session() as session:
        try:
            service = WatchTimeService(session)
            closed = await service.cleanup_orphan_active_sessions(
                media_clients=app.state.media_clients,
                scheduler=getattr(app.state, "scheduler", None),
                commit=True,
            )
            if closed > 0:
                logger.info("兜底巡检清理孤立挂起播放会话数: {}", closed)
                await emit_notification_safely(
                    app,
                    OrphanSessionsSummaryPayload(closed_count=closed),
                    session=session,
                )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("执行孤立播放会话清理任务时出错: {}", exc)
            await session.rollback()
        finally:
            await session.close()


@scheduled_job(
    "interval", minutes=10, id="retry_pending_nsfw_revokes", replace_existing=True
)
async def retry_pending_nsfw_revokes() -> None:
    """重试此前因外部服务器不可用而未完成的 NSFW 撤权任务。"""
    app = get_current_app()

    async with async_session() as session:
        try:
            account_service = AccountService(app, session)
            pending = account_service.get_pending_nsfw_revokes()
            server_repo = ServerRepository(session)
            failed_alerts: list[tuple[int, str, int, int]] = []
            for server_id, media_ids in list(pending.items()):
                if not media_ids:
                    pending.pop(server_id, None)
                    continue
                revoked, failed = await account_service.revoke_server_nsfw(
                    server_id, list(media_ids)
                )
                logger.info(
                    "重试 NSFW 撤权完成: server_id={}, 成功={}, 仍待重试={}",
                    server_id,
                    revoked,
                    failed,
                )
                if failed > 0:
                    srv = await server_repo.get_by_id(server_id)
                    server_name = srv.name if srv is not None else f"Server-{server_id}"
                    remaining_count = len(pending.get(server_id) or media_ids)
                    failed_alerts.append(
                        (server_id, server_name, remaining_count, failed)
                    )

            for server_id, server_name, remaining_count, failed in failed_alerts:
                await emit_notification_safely(
                    app,
                    NsfwRevokeRetryAlertPayload(
                        server_name=server_name,
                        pending_count=remaining_count,
                        failed_count=failed,
                        error_message=(
                            f"仍有 {failed} 个媒体账号 NSFW 撤权失败，将在后续周期继续重试"
                        ),
                    ),
                    server_id=server_id,
                    source_key=f"nsfw_retry:{server_id}",
                    session=session,
                )
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception("重试 NSFW 撤权任务时出错: {}", e)
            await session.rollback()
        finally:
            await session.close()


@scheduled_job(
    "interval", minutes=2, id="retry_pending_security_locks", replace_existing=True
)
async def retry_pending_security_locks() -> None:
    """重试因服务器离线或程序重启而未在外部媒体服务器生效的安全锁定。"""
    app = get_current_app()

    try:
        done, pending = await enforce_pending_security_locks(app)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.exception("重试安全锁定任务出错: {}", exc)
        return
    if done or pending:
        logger.info("重试安全锁定: 已停用={}, 仍待重试={}", done, pending)


@scheduled_job(
    "cron", hour=1, minute=0, id="cleanup_inactive_users", replace_existing=True
)
async def cleanup_inactive_users() -> None:
    """清理不在群组内的成员账户和数据"""
    if (
        ConfigRepository.cache.get(
            ConfigRepository.KEY_ENABLE_CLEANUP_INACTIVE_USERS, "false"
        )
        != "true"
    ):
        return

    app = get_current_app()

    async with async_session() as session:
        try:
            telegram_repo = TelegramRepository(session)
            user_service = UserService(app, session)
            client: TelethonClientWarper = app.state.telethon_client

            users = await telegram_repo.get_all_users()
            logger.info("开始检查非群组成员清理任务，当前总用户数: {}", len(users))
            # 循环内的删号可能回滚会话并使 ORM 对象过期，提前取出标量
            member_ids = [int(user.id) for user in users if not user.is_admin]

            checked_count = 0
            cleaned_users: list[str] = []
            failed_users: list[str] = []

            for uid in member_ids:
                checked_count += 1
                try:
                    participant = await client.get_participant(uid)
                except FloodWaitError:
                    raise
                except (RPCError, ValueError) as exc:
                    # 单个无法解析的用户不应中断整批巡检
                    logger.warning("无法核验用户 {} 的群成员身份，已跳过: {}", uid, exc)
                    failed_users.append(f"{uid}: 无法核验成员身份")
                    continue
                if not participant:
                    logger.info("用户 {} 不在群组中，开始清理...", uid)
                    result = await user_service.delete_account(uid, "both")
                    if result.success:
                        logger.info("用户 {} 清理成功: {}", uid, result.message)
                        cleaned_users.append(str(uid))
                    else:
                        logger.error("用户 {} 清理失败: {}", uid, result.message)
                        failed_users.append(f"{uid}: {result.message}")

            # 清理或失败任一非零时均发射汇总，避免全量清理失败被静默吞掉
            if cleaned_users or failed_users:
                await emit_notification_safely(
                    app,
                    CleanupInactiveSummaryPayload(
                        checked_count=checked_count,
                        cleaned_count=len(cleaned_users),
                        failed_count=len(failed_users),
                        cleaned_users=cleaned_users,
                        failed_users=failed_users,
                    ),
                    session=session,
                )
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception("清理非群组成员任务出错: {}", e)
            await session.rollback()
        finally:
            await session.close()

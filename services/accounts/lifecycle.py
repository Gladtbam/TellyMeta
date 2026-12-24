"""账号到期提醒、封禁、删除与校准。"""

from datetime import timedelta
from typing import Literal

from httpx2 import HTTPError, HTTPStatusError
from loguru import logger

from core.media_utils import get_account_lock
from models.orm import MediaUser
from services.accounts.base import PendingNotification
from services.accounts.renewal import (
    EXPIRY_RESCUE_JITTER_GRACE,
    AccountRenewal,
    AutoRenewOutcome,
)
from services.external_accounts import delete_external_account
from services.job_schedule import (
    parse_lifecycle_job_account,
    remove_account_lifecycle_jobs,
    schedule_account_lifecycle_jobs,
)
from services.notification_renderer import (
    AccountDeletedPayload,
    AutoRenewFailedPayload,
    EffectiveEconomyContext,
    ExpiryBanPayload,
    GraceDeleteReminderPayload,
    NotificationPayload,
    PreExpiryReminderPayload,
)
from services.watch_time.renewal import evaluate_watch_time_renewal

# 删除时间已过去这么久仍未执行，说明当时程序未运行或服务器停用、离线
MISSED_DELETION_TOLERANCE = timedelta(hours=1)


class AccountLifecycle(AccountRenewal):
    """由定时任务驱动的账号到期处理。"""

    async def process_pre_expiry_check(
        self,
        user_id: int,
        server_id: int,
        *,
        pre_expiry_window: timedelta = timedelta(hours=24),
    ) -> Literal[
        "reminded",
        "not_due",
        "already_expired",
        "banned",
        "missing",
        "server_disabled",
    ]:
        """处理单个媒体账号临近到期节点检查：仅评估并推送当前续期条件与到期提醒

        到达有效期的实际自动续期统一推迟至 ``expires_at`` 到期节点（由 ``ban_expired_account``
        前置复核或过期扫描触发），确保用户能在到期前充分利用剩余时间达成免分观影条件。

        Args:
            user_id: Telegram 用户 ID。
            server_id: 目标媒体服务器 ID。
            pre_expiry_window: 临近到期判定窗口（默认到期前 24 小时）。

        Returns:
            执行结果状态字面量，便于单次任务调度器与测试观测结果分流。
        """
        reminder_payload: PreExpiryReminderPayload | None = None
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            fresh_mu = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if fresh_mu is None:
                remove_account_lifecycle_jobs(self._get_scheduler(), user_id, server_id)
                return "missing"
            if fresh_mu.is_banned:
                schedule_account_lifecycle_jobs(
                    self._get_scheduler(), fresh_mu, now=self._now()
                )
                return "banned"

            now = self._now()
            if fresh_mu.expires_at > now + pre_expiry_window:
                schedule_account_lifecycle_jobs(
                    self._get_scheduler(), fresh_mu, now=now
                )
                return "not_due"
            if fresh_mu.expires_at <= now:
                return "already_expired"

            fresh_srv = await self.server_repo.get_by_id(server_id, fresh=True)
            if fresh_srv is None or not fresh_srv.is_enabled:
                return "server_disabled"

            wt_status = evaluate_watch_time_renewal(
                fresh_srv,
                fresh_mu,
                global_watch_time_enabled=await self.config_repo.is_watch_time_enabled(),
            )
            economy = EffectiveEconomyContext.from_cache(fresh_srv)
            auto_renew_flag = bool(fresh_mu.auto_renew)
            points_renew_score: int | None = None
            user_score: int | None = None
            if economy.effective_points_renew:
                points_renew_score = max(
                    0, int(await self.telegram_repo.get_renew_score(scope="renew"))
                )
                if auto_renew_flag:
                    tg_user = await self.telegram_repo.get_by_id(user_id)
                    user_score = int(tg_user.score) if tg_user is not None else 0

            reminder_payload = PreExpiryReminderPayload(
                server_name=fresh_srv.name,
                media_name=fresh_mu.media_name,
                expires_at=fresh_mu.expires_at,
                auto_renew_enabled=auto_renew_flag,
                watch_eligible=wt_status.is_eligible,
                watch_status_text=wt_status.status_text,
                points_renew_score=points_renew_score,
                user_score=user_score,
                economy=economy,
            )

        # 释放非重入账号锁后再投递统一通知管线，防止阻塞同账号其他操作
        if reminder_payload is not None:
            await self._emit_notification(
                reminder_payload,
                user_id=user_id,
                server_id=server_id,
                source_key=f"pre_expiry:{user_id}:{server_id}",
            )
        return "reminded"

    async def ban_expired_account(
        self,
        user_id: int,
        server_id: int,
        *,
        check_auto_renew: bool = True,
    ) -> Literal["renewed", "banned", "skipped", "retryable_error"]:
        """对单个到期媒体账号执行到期自动续期复核与过期封禁落库及宽限删号调度

        Args:
            user_id: Telegram 用户 ID。
            server_id: 目标媒体服务器 ID。
            check_auto_renew: 是否在封禁前复核一次自动续期资格（默认 ``True``）。

        Returns:
            ``"renewed"``、``"banned"``、``"skipped"`` 或 ``"retryable_error"``。
        """
        # 先在单账号锁内校验是否已失效/并发续期；由于后续可能调用内部同样申请 get_account_lock 的
        # try_auto_renew_account，而 asyncio.Lock 非重入，这里校验后需立即释放锁以防自死锁
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            pre_mu = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            pre_now = self._now()
            if pre_mu is None:
                remove_account_lifecycle_jobs(self._get_scheduler(), user_id, server_id)
                return "skipped"
            if pre_mu.is_banned or pre_mu.expires_at > pre_now:
                schedule_account_lifecycle_jobs(
                    self._get_scheduler(), pre_mu, now=pre_now
                )
                return "skipped"

        failed_auto_outcome: AutoRenewOutcome | None = None
        if check_auto_renew:
            auto_outcome = await self.try_auto_renew_account(
                user_id,
                server_id,
                anchor_rescue_grace=EXPIRY_RESCUE_JITTER_GRACE,
            )
            if auto_outcome.renewed:
                logger.info(
                    "到期封禁前复核触发自动续期成功，跳过封禁媒体账号: {} Server: {}",
                    user_id,
                    server_id,
                )
                return "renewed"
            if auto_outcome.retryable_error:
                logger.warning(
                    "自动续期媒体账号外部核验临时失败，本次跳过封禁等待重试: {} Server: {}",
                    user_id,
                    server_id,
                )
                return "retryable_error"
            if auto_outcome.failure_notifiable:
                failed_auto_outcome = auto_outcome

        pending_payloads: list[NotificationPayload] = []
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            fresh_user = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            now = self._now()
            if fresh_user is None:
                remove_account_lifecycle_jobs(self._get_scheduler(), user_id, server_id)
                return "skipped"
            if (
                fresh_user.is_admin_bound
                or fresh_user.is_banned
                or fresh_user.expires_at > now
            ):
                logger.info(
                    "媒体账号状态已变更或并发完成续期，跳过本次过期封禁: {} (ID: {}) Server: {}",
                    user_id,
                    fresh_user.media_id,
                    server_id,
                )
                schedule_account_lifecycle_jobs(
                    self._get_scheduler(), fresh_user, now=now
                )
                return "skipped"

            client = self.media_clients.get(fresh_user.server_id)
            if not client:
                logger.warning(
                    "未找到服务器实例(ID: {})，跳过封禁过期媒体账号: {} (ID: {})",
                    fresh_user.server_id,
                    fresh_user.id,
                    fresh_user.media_id,
                )
                return "retryable_error"

            try:
                logger.info(
                    "封禁过期媒体账号: {} (ID: {}) Server: {}",
                    fresh_user.id,
                    fresh_user.media_id,
                    fresh_user.server_id,
                )
                await client.ban_or_unban(user_id=fresh_user.media_id, is_ban=True)
            except HTTPStatusError as e:
                if e.response.status_code == 404:
                    # 媒体服务器账户已不存在时，仍标记封禁并按到期时间+宽限天数进入待删除队列
                    logger.warning(
                        "封禁过期媒体账号时媒体服务器账户不存在(404)，标记待删除: {} (ID: {})",
                        fresh_user.id,
                        fresh_user.media_id,
                    )
                else:
                    logger.error(
                        "封禁过期媒体账号失败，保留未封禁状态以便重试: {} (ID: {})，状态码: {}",
                        fresh_user.id,
                        fresh_user.media_id,
                        e.response.status_code,
                    )
                    return "retryable_error"
            except (HTTPError, ValueError) as e:
                logger.error(
                    "封禁过期媒体账号失败，保留未封禁状态以便重试: {} (ID: {})，错误: {}",
                    fresh_user.id,
                    fresh_user.media_id,
                    e,
                )
                return "retryable_error"

            fresh_user = await self.media_repo.mark_banned(fresh_user)
            schedule_account_lifecycle_jobs(self._get_scheduler(), fresh_user, now=now)

            fresh_srv = await self.server_repo.get_by_id(server_id, fresh=True)
            server_name = (
                fresh_srv.name if fresh_srv is not None else f"Server {server_id}"
            )
            policy_cfg = await self.config_repo.get_policy_config()
            grace_days = max(0, int(policy_cfg["account_delete_grace_days"]))
            economy = EffectiveEconomyContext.from_cache(fresh_srv)
            points_renew_score = (
                max(0, int(await self.telegram_repo.get_renew_score(scope="renew")))
                if economy.effective_points_renew
                else None
            )
            if failed_auto_outcome is not None:
                pending_payloads.append(
                    AutoRenewFailedPayload(
                        server_name=server_name,
                        media_name=fresh_user.media_name,
                        expires_at=fresh_user.expires_at,
                        reason="",
                        grace_days=grace_days,
                        required_score=failed_auto_outcome.required_score,
                        user_score=failed_auto_outcome.user_score,
                        watch_status_text=failed_auto_outcome.watch_status_text,
                        will_ban=True,
                        economy=economy,
                    )
                )
            pending_payloads.append(
                ExpiryBanPayload(
                    server_name=server_name,
                    media_name=fresh_user.media_name,
                    expires_at=fresh_user.expires_at,
                    delete_at=fresh_user.delete_at,
                    grace_days=grace_days,
                    points_renew_score=points_renew_score,
                    economy=economy,
                )
            )

        for payload in pending_payloads:
            await self._emit_notification(
                payload,
                user_id=user_id,
                server_id=server_id,
                source_key=f"{payload.event.value}:{user_id}:{server_id}",
            )
        return "banned"

    async def process_grace_delete_reminder(
        self,
        user_id: int,
        server_id: int,
        *,
        reminder_window: timedelta = timedelta(hours=24),
    ) -> Literal[
        "reminded",
        "not_due",
        "already_due",
        "already_sent",
        "not_banned",
        "missing",
        "server_disabled",
    ]:
        """在宽限期删号前 24 小时发送最终清理预警，并持久化去重标记防止重复触发。

        Args:
            user_id: Telegram 用户 ID。
            server_id: 目标媒体服务器 ID。
            reminder_window: 删号前预警提前窗口（默认 24 小时）。

        Returns:
            执行状态字面量，便于单次调度任务及测试观测结果分流。
        """
        payload: GraceDeleteReminderPayload | None = None
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            fresh_mu = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            now = self._now()
            if fresh_mu is None:
                remove_account_lifecycle_jobs(self._get_scheduler(), user_id, server_id)
                return "missing"
            if not fresh_mu.is_banned or fresh_mu.delete_at is None:
                schedule_account_lifecycle_jobs(
                    self._get_scheduler(), fresh_mu, now=now
                )
                return "not_banned"
            if fresh_mu.grace_delete_reminder_sent:
                schedule_account_lifecycle_jobs(
                    self._get_scheduler(), fresh_mu, now=now
                )
                return "already_sent"
            if fresh_mu.delete_at <= now:
                return "already_due"
            if fresh_mu.delete_at - reminder_window > now:
                schedule_account_lifecycle_jobs(
                    self._get_scheduler(), fresh_mu, now=now
                )
                return "not_due"

            fresh_srv = await self.server_repo.get_by_id(server_id, fresh=True)
            if fresh_srv is None or not fresh_srv.is_enabled:
                return "server_disabled"

            fresh_mu.grace_delete_reminder_sent = True
            await self.media_repo.session.commit()

            policy_cfg = await self.config_repo.get_policy_config()
            grace_days = max(0, int(policy_cfg["account_delete_grace_days"]))
            economy = EffectiveEconomyContext.from_cache(fresh_srv)
            points_renew_score = (
                max(0, int(await self.telegram_repo.get_renew_score(scope="renew")))
                if economy.effective_points_renew
                else None
            )
            remaining_hours = max(
                1, round((fresh_mu.delete_at - now).total_seconds() / 3600)
            )
            payload = GraceDeleteReminderPayload(
                server_name=fresh_srv.name,
                media_name=fresh_mu.media_name,
                delete_at=fresh_mu.delete_at,
                remaining_hours=remaining_hours,
                grace_days=grace_days,
                points_renew_score=points_renew_score,
                economy=economy,
            )

        if payload is not None:
            await self._emit_notification(
                payload,
                user_id=user_id,
                server_id=server_id,
                source_key=f"grace_delete_reminder:{user_id}:{server_id}",
            )
        return "reminded"

    async def delete_expired_banned_account(
        self, user_id: int, server_id: int
    ) -> Literal["deleted", "skipped", "retryable_error"]:
        """对单个宽限期届满的已过期封禁账号执行外部删除与本地清理

        严格检查 ``is_banned == True`` 且 ``delete_at <= now``，绝不误删仅处于
        超流停用（``is_traffic_suspended == True``）但未过期封禁的账号（遵循 ADR-0002）。

        因停机、服务器停用或离线而错过删除时间时，成员在此期间无法续期，因此重新给出完整的
        宽限期并再次提醒，而不是立即删除。

        Args:
            user_id: Telegram 用户 ID。
            server_id: 目标媒体服务器 ID。

        Returns:
            ``"deleted"``、``"skipped"`` 或 ``"retryable_error"``。
        """
        deleted_payload: AccountDeletedPayload | None = None
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            fresh_user = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            now = self._now()
            if fresh_user is None:
                remove_account_lifecycle_jobs(self._get_scheduler(), user_id, server_id)
                return "skipped"
            if (
                fresh_user.is_admin_bound
                or not fresh_user.is_banned
                or fresh_user.delete_at is None
            ):
                schedule_account_lifecycle_jobs(
                    self._get_scheduler(), fresh_user, now=now
                )
                return "skipped"
            if fresh_user.delete_at > now:
                schedule_account_lifecycle_jobs(
                    self._get_scheduler(), fresh_user, now=now
                )
                return "skipped"

            client = self.media_clients.get(fresh_user.server_id)
            if not client:
                logger.warning(
                    "未找到服务器实例(ID: {})，保留过期封禁媒体账号本地记录以便重试: {} (ID: {})",
                    fresh_user.server_id,
                    fresh_user.id,
                    fresh_user.media_id,
                )
                return "retryable_error"

            if now - fresh_user.delete_at > MISSED_DELETION_TOLERANCE:
                # 服务器恢复后才重新计算，否则停用期间反复顺延，恢复时剩余的时间长短不定
                if not await client.is_online():
                    return "retryable_error"
                await self._restart_deletion_grace(fresh_user)
                if fresh_user.delete_at > now:
                    schedule_account_lifecycle_jobs(
                        self._get_scheduler(), fresh_user, now=now
                    )
                    return "skipped"

            if await delete_external_account(client, fresh_user) is None:
                return "retryable_error"

            fresh_srv = await self.server_repo.get_by_id(server_id, fresh=True)
            server_name = (
                fresh_srv.name if fresh_srv is not None else f"Server {server_id}"
            )
            media_name = str(fresh_user.media_name)
            economy = EffectiveEconomyContext.from_cache(fresh_srv)
            await self.media_repo.delete(fresh_user)
            remove_account_lifecycle_jobs(self._get_scheduler(), user_id, server_id)
            deleted_payload = AccountDeletedPayload(
                server_name=server_name,
                media_name=media_name,
                reason="过期封禁宽限期届满未续期",
                deleted_at=now,
                economy=economy,
            )

        if deleted_payload is not None:
            await self._emit_notification(
                deleted_payload,
                user_id=user_id,
                server_id=server_id,
                source_key=f"account_deleted:{user_id}:{server_id}",
            )
        return "deleted"

    async def _restart_deletion_grace(self, account: MediaUser) -> None:
        """重新计算已错过删除时间的账号的宽限期；宽限期设为 0 天时仍会立即删除。"""
        missed_at = account.delete_at
        account = await self.media_repo.mark_banned(account)
        logger.warning(
            "账号 {} (Server: {}) 错过了原定删除时间 {}，宽限期重新计算至 {}",
            account.id,
            account.server_id,
            missed_at,
            account.delete_at,
        )

    async def calibrate_account_lifecycles(
        self, *, server_id: int | None = None
    ) -> dict[str, int]:
        """校准存量与恢复期媒体账号的锚定周期、遗漏状态与精准调度节点

        副作用：
        - 为缺少锚定基准或 ``delete_at`` 的老账号平滑补全（支持按 ``server_id`` 过滤以适配单服启用）；
        - 清理调度器中已无对应数据库记录或已所属停用服务器的孤立单次任务；
        - 按单账号锁逐个补齐停机期间错过的账期重置、到期封禁、宽限删号及临近窗口自动保活，
          并为启用服务器下的存活账号重新注册/同步未来的单次调度节点；停用服务器跳过外部通信并清除调度节点。

        Args:
            server_id: 可选仅校准指定服务器 ID；为 ``None`` 时全平台全量校准。

        Returns:
            统计各项恢复与校准数量的字典。
        """
        await self.flush_pending_traffic()
        now = self._now()
        scheduler = self._get_scheduler()
        summary = {
            "backfilled_anchors": await self.media_repo.backfill_missing_billing_anchors(
                now=now, server_id=server_id
            ),
            "backfilled_delete_at": await self.media_repo.backfill_missing_delete_at(
                now=now, server_id=server_id
            ),
            "resets": 0,
            "unsuspended": 0,
            "auto_renewed": 0,
            "banned": 0,
            "deleted": 0,
            "calibrated": 0,
            "orphan_jobs_removed": 0,
        }

        target_pairs = await self.media_repo.list_account_pairs(server_id=server_id)
        await self.media_repo.end_clean_read_tx()

        if server_id is None and scheduler is not None:
            # 全局全量校准时同步剔除库中已不存在对应 MediaUser 记录的残留孤立任务
            valid_pairs = set(target_pairs)
            for job in list(scheduler.get_jobs()):
                job_id = getattr(job, "id", "")
                if not isinstance(job_id, str):
                    continue
                parsed = parse_lifecycle_job_account(job_id)
                if parsed is not None and parsed not in valid_pairs:
                    remove_account_lifecycle_jobs(scheduler, parsed[0], parsed[1])
                    summary["orphan_jobs_removed"] += 1

        pending_notifications: list[PendingNotification] = []
        for uid, sid in target_pairs:
            async with get_account_lock(uid, sid):
                await self.media_repo.end_clean_read_tx()
                fresh_mu = await self.media_repo.get_by_id(uid, sid, fresh=True)
                if fresh_mu is None:
                    remove_account_lifecycle_jobs(scheduler, uid, sid)
                    continue
                fresh_srv = await self.server_repo.get_by_id(sid, fresh=True)
                (
                    reset_done,
                    unsuspended,
                ) = await self._reconcile_account_traffic_step_locked(
                    fresh_mu,
                    fresh_srv,
                    now,
                    scheduler,
                    pending_notifications=pending_notifications,
                )
                if reset_done:
                    summary["resets"] += 1
                if unsuspended:
                    summary["unsuspended"] += 1

                is_banned = bool(fresh_mu.is_banned)
                expires_at = fresh_mu.expires_at
                delete_at = fresh_mu.delete_at
                srv_enabled = bool(fresh_srv is not None and fresh_srv.is_enabled)

            # 停用服务器已断开外部客户端连接，禁止发外部删号/封禁/自动续期请求，仅保留数据并在末段移除其调度节点
            if not srv_enabled:
                remove_account_lifecycle_jobs(scheduler, uid, sid)
                continue

            # get_account_lock 为非重入 asyncio.Lock，释放锁后再调用同样内部加锁的生命周期入口以防自死锁
            if is_banned and delete_at is not None and delete_at <= now:
                if await self.delete_expired_banned_account(uid, sid) == "deleted":
                    summary["deleted"] += 1
                    continue
            elif not is_banned and expires_at <= now:
                # 已到期的账号由 ban_expired_account 先复核自动续期（达标时长/积分），不满足再封禁
                ban_res = await self.ban_expired_account(uid, sid)
                if ban_res == "renewed":
                    summary["auto_renewed"] += 1
                elif ban_res == "banned":
                    summary["banned"] += 1

            async with get_account_lock(uid, sid):
                await self.media_repo.end_clean_read_tx()
                final_mu = await self.media_repo.get_by_id(uid, sid, fresh=True)
                if final_mu is None:
                    remove_account_lifecycle_jobs(scheduler, uid, sid)
                    continue
                final_srv = await self.server_repo.get_by_id(sid, fresh=True)
                if final_srv is not None and final_srv.is_enabled:
                    schedule_account_lifecycle_jobs(scheduler, final_mu, now=now)
                    summary["calibrated"] += 1
                else:
                    remove_account_lifecycle_jobs(scheduler, uid, sid)

        await self._flush_pending_notifications(pending_notifications)

        return summary

"""流量包、流量周期与超流停用。"""

import math
from dataclasses import replace as dataclass_replace
from datetime import datetime, timedelta
from typing import Any, Literal

from loguru import logger
from sqlalchemy.exc import SQLAlchemyError

from core.billing_anchor import backfill_billing_cycle, resolve_anchored_cycle_window
from core.economy_policy import (
    BYTES_PER_GIB,
    TrafficBalance,
    calculate_traffic_balances,
    calculate_traffic_pack_points_cost,
    calculate_traffic_pack_unit_bytes,
    evaluate_traffic_pack_access,
    sync_traffic_alert_flags,
)
from core.media_utils import get_account_lock
from core.time_utils import format_local
from models.nginx import format_traffic_bytes
from models.orm import MediaUser, ScoreReason, ServerInstance
from repositories.config_repo import ConfigRepository
from services.accounts.base import (
    ADMIN_BOUND_REJECTION,
    AccountBase,
    PendingNotification,
)
from services.job_schedule import (
    clear_traffic_unsuspend_job,
    remove_account_lifecycle_jobs,
    schedule_account_lifecycle_jobs,
    schedule_traffic_unsuspend_retry,
)
from services.notification_renderer import (
    AdminUserActionPayload,
    BatchTrafficReleaseSummaryPayload,
    BillingCycleResetPayload,
    EffectiveEconomyContext,
    TrafficUnsuspendedPayload,
)
from services.result import Result
from services.traffic_suspension import (
    SuspensionRelease,
    SuspensionStatus,
    release_traffic_suspension_locked,
)


def format_traffic_release_summary(
    released_count: int, failed_count: int, *, as_suffix: bool = False
) -> str:
    """统一格式化关闭流量或超流自动停用开关后的账号释放结果说明

    Args:
        released_count: 本次成功清除或释放的超流停用账号数量。
        failed_count: 外部媒体服务器解封失败、待后续重试的账号数量。
        as_suffix: 为 ``True`` 时返回拼接在单服更新消息后的后缀；为 ``False`` 时返回完整全局提示。

    Returns:
        格式化后的提示文本；当没有任何超流停用账号受影响时返回空字符串。
    """
    if failed_count > 0:
        if as_suffix:
            return f"；已处理 {released_count} 个超流停用账号，另有 {failed_count} 个外部解封失败，请重试"
        return (
            f"已关闭全局流量开关并释放 {released_count} 个超流停用账号，"
            f"另有 {failed_count} 个账号外部解封失败，请检查媒体服务器后重试。"
        )
    if released_count > 0:
        if as_suffix:
            return f"；已自动释放 {released_count} 个超流停用账号（历史流量已保留）"
        return f"已关闭全局流量开关，并安全释放 {released_count} 个超流停用账号（历史流量已永久保留）。"
    return ""


class AccountTraffic(AccountBase):
    """管理账号的流量额度，并在恢复额度后解除超流停用。"""

    async def redeem_traffic_pack(
        self, user_id: int, server_id: int, quantity: int = 1
    ) -> Result:
        """消耗 Telegram 积分兑换指定媒体账号的单期流量包，并在安全时自动解除超流停用

        严格校验 ``积分启用 ∩ 流量包积分开关 ∩ 全局与单服有限配额限流 ∩ 单服 allow_traffic_pack``；
        单价支持单服 ``fixed`` / ``ratio``（最低 1 积分），购买余额仅限本周期有效，随 ``next_reset_at`` 清零。

        Args:
            user_id: Telegram 用户 ID。
            server_id: 目标媒体服务器 ID。
            quantity: 兑换份数（必须 >= 1）。

        Returns:
            包含成功状态、提示文案及 ``extra_data`` 账务明细的 ``Result`` 对象。
        """
        if quantity < 1:
            return Result(False, "兑换数量至少为 1 份。")

        allowed, reason = await self.config_repo.check_points_feature(
            ConfigRepository.KEY_ENABLE_POINTS_TRAFFIC_PACK
        )
        global_traffic_on = await self.config_repo.is_traffic_enabled()

        should_unban_external = False
        server_name = ""
        media_name = ""
        new_pack_bytes = 0
        remaining_score = 0
        still_banned = False
        still_admin_suspended = False
        next_reset_at: datetime | None = None
        total_cost = 0
        added_bytes = 0
        unsuspended_payload: TrafficUnsuspendedPayload | None = None

        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            media_user = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            server = await self.server_repo.get_by_id(server_id, fresh=True)
            gate_ok, gate_reason = evaluate_traffic_pack_access(
                server,
                points_pack_allowed=allowed,
                points_pack_reason=reason,
                global_traffic_enabled=global_traffic_on,
            )
            if not gate_ok:
                return Result(False, gate_reason)
            if media_user is None:
                return Result(False, "您尚未注册该服务器，请先注册后再兑换流量包。")
            if media_user.is_admin_bound:
                return Result(False, ADMIN_BOUND_REJECTION)

            assert server is not None
            renew_score = (
                await self.telegram_repo.get_renew_score(scope="traffic_pack")
                if server.traffic_pack_points_mode != "fixed"
                else 0
            )
            unit_cost = calculate_traffic_pack_points_cost(server, renew_score)
            unit_bytes = calculate_traffic_pack_unit_bytes(server)
            total_cost = unit_cost * quantity
            added_bytes = unit_bytes * quantity

            server_name = server.name
            media_name = media_user.media_name

            deducted = await self.telegram_repo.deduct_score_if_sufficient(
                user_id,
                total_cost,
                reason=ScoreReason.TRAFFIC_PACK,
                detail=server_name,
            )
            if not deducted:
                return Result(
                    False,
                    f"兑换失败，您的积分不足，兑换需要 {total_cost} 积分。",
                )

            async def refund() -> None:
                await self.telegram_repo.update_score(
                    user_id,
                    total_cost,
                    reason=ScoreReason.TRAFFIC_PACK,
                    detail=server_name,
                )

            try:
                fresh_mu = await self.media_repo.get_by_id(
                    user_id, server_id, fresh=True
                )
                if fresh_mu is None:
                    await refund()
                    return Result(False, "媒体账号状态已变更，已退回积分。")

                still_banned = bool(fresh_mu.is_banned)
                still_admin_suspended = bool(fresh_mu.is_admin_suspended)
                release = await self._release_suspension_locked(
                    fresh_mu,
                    server,
                    log_context="兑换流量包解除超流停用",
                    treat_404_as_synced=False,
                )
                if release.status == SuspensionStatus.RETRYABLE_ERROR:
                    await refund()
                    if release.external is not None and release.external.missing_client:
                        return Result(
                            False,
                            "兑换失败，服务器客户端未连接，积分已退回，请稍后重试。",
                        )
                    return Result(
                        False,
                        "兑换失败，恢复媒体账号状态时出错，积分已退回，请联系管理员。",
                    )
                should_unban_external = release.restored

                fresh_mu.traffic_pack_bytes = (
                    max(0, int(fresh_mu.traffic_pack_bytes or 0)) + added_bytes
                )

                bal = calculate_traffic_balances(
                    server.traffic_quota_bytes,
                    fresh_mu.cycle_traffic_adjustment_bytes,
                    fresh_mu.cycle_traffic_bytes,
                    fresh_mu.traffic_pack_bytes,
                )
                sync_traffic_alert_flags(fresh_mu, bal)

                await self.media_repo.session.commit()
                await self.media_repo.session.refresh(fresh_mu)
                new_pack_bytes = int(fresh_mu.traffic_pack_bytes)
                next_reset_at = fresh_mu.next_reset_at
                tg_user = await self.telegram_repo.get_or_create(user_id)
                remaining_score = int(tg_user.score)
                if should_unban_external:
                    unsuspended_payload = TrafficUnsuspendedPayload(
                        server_name=server_name,
                        media_name=media_name,
                        recovery_reason="traffic_pack",
                        added_bytes=added_bytes,
                        total_pack_bytes=new_pack_bytes,
                        next_reset_at=next_reset_at,
                        still_expiry_banned=False,
                        economy=EffectiveEconomyContext.from_cache(server),
                    )
            except (SQLAlchemyError, ValueError, RuntimeError) as exc:
                logger.exception(
                    "兑换流量包提交数据库失败，退回已扣积分: user_id={}, server_id={}, err={}",
                    user_id,
                    server_id,
                    exc,
                )
                await self.media_repo.session.rollback()
                await refund()
                return Result(
                    False, "兑换过程中发生数据库异常，积分已退回，请稍后重试。"
                )

        if unsuspended_payload is not None:
            await self._emit_notification(
                unsuspended_payload,
                user_id=user_id,
                server_id=server_id,
                source_key=f"traffic_unsuspended:{user_id}:{server_id}:traffic_pack",
            )

        added_str = format_traffic_bytes(added_bytes)
        total_pack_str = format_traffic_bytes(new_pack_bytes)
        reset_clause = (
            f"仅限当前账期有效，将于 {format_local(next_reset_at, '%Y-%m-%d %H:%M')} 清零。"
            if next_reset_at is not None
            else "仅限当前账期有效，将于本周期重置时清零。"
        )
        if should_unban_external:
            msg = (
                f"流量包兑换成功（+{added_str}，消耗 {total_cost} 积分），"
                f"当前流量包余额 {total_pack_str}，已为您立即解除超流停用。{reset_clause}"
            )
        elif still_admin_suspended:
            msg = (
                f"流量包兑换成功（+{added_str}，消耗 {total_cost} 积分），"
                f"当前流量包余额 {total_pack_str}。{reset_clause}由于账号仍处于管理员停用状态，请联系管理员恢复。"
            )
        elif still_banned:
            msg = (
                f"流量包兑换成功（+{added_str}，消耗 {total_cost} 积分），"
                f"当前流量包余额 {total_pack_str}。{reset_clause}由于账号仍处于过期封禁状态，续期后将恢复播放。"
            )
        else:
            msg = (
                f"流量包兑换成功（+{added_str}，消耗 {total_cost} 积分），"
                f"当前流量包余额 {total_pack_str}。{reset_clause}"
            )

        return Result(
            True,
            msg,
            extra_data={
                "added_bytes": added_bytes,
                "cost_score": total_cost,
                "remaining_score": remaining_score,
                "traffic_pack_bytes": new_pack_bytes,
                "is_traffic_suspended": False,
                "unsuspended": should_unban_external,
                "next_reset_at": next_reset_at.isoformat() if next_reset_at else None,
            },
        )

    async def adjust_account_cycle_traffic(
        self,
        user_id: int,
        server_id: int,
        *,
        delta_gib: float = 0.0,
        reset_cycle_usage: bool = False,
        operator_name: str = "管理员",
    ) -> Result:
        """管理员调整指定媒体账号当前账期临时额度（±GiB）或清零当期已用流量，并按 ADR-0002 安全解封

        操作前强制调用 ``flush_pending_traffic()`` 刷盘内存缓冲；仅影响当前账期
        （``cycle_traffic_adjustment_bytes`` / ``cycle_traffic_bytes``），绝不清空历史总流量
        ``total_traffic_bytes``，且清零已用时不清除用户购买的当期流量包余额 ``traffic_pack_bytes``。

        Args:
            user_id: 目标 Telegram 用户 ID。
            server_id: 目标媒体服务器 ID。
            delta_gib: 当期临时配额增减量（GiB，可正可负）。
            reset_cycle_usage: 是否同步清零当期已用流量、既有调额与预警标记。
            operator_name: 发起调额的管理员显示名称。

        Returns:
            操作结果 ``Result``，``extra_data`` 附带调额后流量与解封状态明细。
        """
        if not math.isfinite(delta_gib):
            return Result(False, "调额 GiB 数值无效。")
        delta_bytes = round(delta_gib * BYTES_PER_GIB)
        if not reset_cycle_usage and delta_bytes == 0:
            return Result(False, "请指定非零的临时调额 GiB 或选择清零当期已用流量。")

        await self.flush_pending_traffic()
        now = self._now()
        scheduler = self._get_scheduler()

        unsuspended_payload: TrafficUnsuspendedPayload | None = None
        admin_payload: AdminUserActionPayload | None = None
        result_obj: Result

        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            fresh_mu = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if fresh_mu is None:
                return Result(False, "目标媒体账号不存在。")
            if fresh_mu.is_admin_bound:
                return Result(False, ADMIN_BOUND_REJECTION)
            fresh_srv = await self.server_repo.get_by_id(server_id, fresh=True)
            if fresh_srv is None:
                return Result(False, "所属媒体服务器不存在。")
            global_traffic_on = ConfigRepository.is_traffic_enabled_from_cache()
            if not global_traffic_on:
                return Result(False, "全局流量采集总开关已关闭，不支持当期流量调额。")
            if not fresh_srv.is_enabled or not fresh_srv.enable_traffic:
                return Result(
                    False, "该服务器已停用或未开启流量采集，不支持当期流量调额。"
                )
            if max(0, int(fresh_srv.traffic_quota_bytes or 0)) <= 0:
                return Result(False, "该服务器为不限流模式，无需当期流量调额或清零。")

            if reset_cycle_usage:
                fresh_mu.cycle_traffic_bytes = 0
                fresh_mu.cycle_traffic_adjustment_bytes = 0
                fresh_mu.traffic_alert_80_sent = False
                fresh_mu.traffic_alert_100_sent = False

            if delta_bytes != 0:
                fresh_mu.cycle_traffic_adjustment_bytes = (
                    int(fresh_mu.cycle_traffic_adjustment_bytes or 0) + delta_bytes
                )

            should_release, bal = self._should_release_suspension_locked(
                global_traffic_on, fresh_srv, fresh_mu
            )
            sync_traffic_alert_flags(fresh_mu, bal)

            was_suspended = bool(fresh_mu.is_traffic_suspended)
            unsuspended = False
            retry_scheduled = False
            cleared_while_banned = False
            if was_suspended and should_release:
                status = (
                    await self._release_suspension_locked(
                        fresh_mu,
                        fresh_srv,
                        log_context="管理员当期流量调额解封",
                    )
                ).status
                if status == SuspensionStatus.CLEARED:
                    if fresh_mu.is_banned:
                        cleared_while_banned = True
                    else:
                        unsuspended = True
                elif status == SuspensionStatus.RETRYABLE_ERROR:
                    retry_scheduled = True
                    schedule_traffic_unsuspend_retry(
                        scheduler,
                        user_id,
                        server_id,
                        run_date=now + timedelta(minutes=15),
                    )

            await self.media_repo.session.commit()
            await self.media_repo.session.refresh(fresh_mu)

            economy = EffectiveEconomyContext.from_cache(fresh_srv)
            if unsuspended or cleared_while_banned:
                unsuspended_payload = TrafficUnsuspendedPayload(
                    server_name=fresh_srv.name,
                    media_name=fresh_mu.media_name,
                    recovery_reason="admin_adjust",
                    adjustment_bytes=delta_bytes,
                    reset_cycle_usage=reset_cycle_usage,
                    next_reset_at=fresh_mu.next_reset_at,
                    still_expiry_banned=cleared_while_banned,
                    still_security_locked=fresh_mu.is_security_locked,
                    still_admin_suspended=bool(fresh_mu.is_admin_suspended),
                    economy=economy,
                )
            admin_payload = AdminUserActionPayload(
                action_type="traffic_adjust",
                target_user_id=user_id,
                target_user_name="",
                operator_name=operator_name,
                server_name=fresh_srv.name,
                media_name=fresh_mu.media_name,
                traffic_delta_bytes=delta_bytes if delta_bytes != 0 else None,
                reset_cycle_usage=reset_cycle_usage,
                unsuspended_traffic=(unsuspended or cleared_while_banned),
                economy=economy,
            )

            quota_text = (
                format_traffic_bytes(bal.effective_base_quota_bytes)
                if bal.is_limited
                else "不限流量"
            )
            remain_text = (
                format_traffic_bytes(bal.total_remaining_bytes or 0)
                if bal.total_remaining_bytes is not None
                else "不限"
            )
            actions: list[str] = []
            if reset_cycle_usage:
                actions.append("已清零当期已用流量")
            if delta_bytes != 0:
                sign = "+" if delta_bytes > 0 else "-"
                actions.append(
                    f"当期临时调额 {sign}{format_traffic_bytes(abs(delta_bytes))}"
                )
            suffix = ""
            if unsuspended and fresh_mu.is_security_locked:
                suffix = "，已清除超流停用标记（因账号处于安全锁定，外部保持禁用）"
            elif unsuspended and fresh_mu.is_admin_suspended:
                suffix = "，已清除超流停用标记（因账号被管理员停用，外部保持禁用）"
            elif unsuspended:
                suffix = "，并已自动解除超流停用"
            elif cleared_while_banned:
                suffix = "，已清除超流停用标记（因账号仍处于过期封禁，外部保持禁用）"
            elif retry_scheduled:
                suffix = "，外部媒体服解封暂时失败，已登记自动重试任务"

            msg = (
                f"{'、'.join(actions)}{suffix}。"
                f"当前生效配额: {quota_text}，当期总剩余: {remain_text}。"
            )
            result_obj = Result(
                True,
                msg,
                extra_data={
                    "effective_quota_bytes": (
                        bal.effective_base_quota_bytes if bal.is_limited else 0
                    ),
                    "cycle_traffic_bytes": int(fresh_mu.cycle_traffic_bytes),
                    "cycle_traffic_adjustment_bytes": int(
                        fresh_mu.cycle_traffic_adjustment_bytes
                    ),
                    "traffic_remaining_bytes": bal.base_remaining_bytes,
                    "traffic_total_remaining_bytes": bal.total_remaining_bytes,
                    "is_traffic_suspended": bool(fresh_mu.is_traffic_suspended),
                    "unsuspended": unsuspended,
                },
            )

        if unsuspended_payload is not None:
            await self._emit_notification(
                unsuspended_payload,
                user_id=user_id,
                server_id=server_id,
                source_key=f"traffic_unsuspended:{user_id}:{server_id}:admin_adjust",
            )
        if admin_payload is not None:
            target_name = await self._safe_resolve_user_name(user_id)
            if target_name:
                admin_payload = dataclass_replace(
                    admin_payload, target_user_name=target_name
                )
            await self._emit_notification(
                admin_payload,
                user_id=user_id,
                server_id=server_id,
                source_key=f"admin_traffic_adjust:{user_id}:{server_id}",
            )
        return result_obj

    async def release_traffic_suspensions(
        self,
        server_id: int | None = None,
        *,
        trigger_reason: str = "服务器限流策略或配额变更",
    ) -> tuple[int, int]:
        """关闭流量开关、关闭超流停用或调高/清零服务器配额时，安全批量释放符合条件的超流停用账号

        保留历史总流量，仅在满足最新释放判定且未处于过期封禁（``is_banned``）时才解除外部媒体服务器禁用。

        Args:
            server_id: 目标服务器 ID；为 ``None`` 时扫描全部服务器（用于全局开关关闭）。
            trigger_reason: 批量释放的触发原因描述（用于运维汇总摘要展示）。

        Returns:
            ``(成功清除或释放账号数, 外部解封失败待重试账号数)`` 二元组。
        """
        suspended = await self.media_repo.find_traffic_suspended(server_id)
        if not suspended:
            return 0, 0

        target_pairs = [(int(mu.id), int(mu.server_id)) for mu in suspended]
        # 释放只读扫描快照，保证进入账号锁后能读取最新并发提交状态
        await self.media_repo.end_clean_read_tx()

        released_count = 0
        failed_count = 0
        skipped_banned_count = 0
        released_accounts: list[str] = []
        pending_user_notices: list[PendingNotification] = []
        global_traffic_on = ConfigRepository.is_traffic_enabled_from_cache()

        for uid, sid in target_pairs:
            async with get_account_lock(uid, sid):
                await self.media_repo.end_clean_read_tx()
                fresh_mu = await self.media_repo.get_by_id(uid, sid, fresh=True)
                if fresh_mu is None or not fresh_mu.is_traffic_suspended:
                    continue

                fresh_srv = await self.server_repo.get_by_id(sid, fresh=True)
                should_release, bal = self._should_release_suspension_locked(
                    global_traffic_on, fresh_srv, fresh_mu
                )
                if not should_release:
                    continue

                sync_traffic_alert_flags(fresh_mu, bal)
                was_banned = bool(fresh_mu.is_banned)

                status = (
                    await self._release_suspension_locked(
                        fresh_mu,
                        fresh_srv,
                        log_context="释放超流停用外部解封",
                    )
                ).status
                if status == SuspensionStatus.CLEARED:
                    await self.media_repo.session.commit()
                    released_count += 1
                    srv_name = (
                        fresh_srv.name if fresh_srv is not None else f"Server {sid}"
                    )
                    if was_banned:
                        skipped_banned_count += 1
                    else:
                        released_accounts.append(str(fresh_mu.media_name))
                    pending_user_notices.append(
                        PendingNotification(
                            payload=TrafficUnsuspendedPayload(
                                server_name=srv_name,
                                media_name=fresh_mu.media_name,
                                recovery_reason="server_policy_change",
                                next_reset_at=fresh_mu.next_reset_at,
                                still_expiry_banned=was_banned,
                                still_security_locked=fresh_mu.is_security_locked,
                                still_admin_suspended=bool(fresh_mu.is_admin_suspended),
                                economy=EffectiveEconomyContext.from_cache(fresh_srv),
                            ),
                            user_id=uid,
                            server_id=sid,
                            source_key=f"traffic_unsuspended:{uid}:{sid}:server_policy_change",
                        )
                    )
                elif status == SuspensionStatus.RETRYABLE_ERROR:
                    failed_count += 1
                    schedule_traffic_unsuspend_retry(
                        self._get_scheduler(),
                        uid,
                        sid,
                        run_date=self._now() + timedelta(minutes=15),
                    )
                    await self.media_repo.session.commit()

        await self._flush_pending_notifications(pending_user_notices)

        if released_count > 0 or failed_count > 0:
            if server_id is not None:
                srv_obj = await self.server_repo.get_by_id(server_id, fresh=True)
                summary_server_name = (
                    srv_obj.name if srv_obj is not None else f"Server {server_id}"
                )
            else:
                summary_server_name = "全局全部服务器"
            await self._emit_notification(
                BatchTrafficReleaseSummaryPayload(
                    server_name=summary_server_name,
                    trigger_reason=trigger_reason,
                    released_count=released_count,
                    skipped_banned_count=skipped_banned_count,
                    failed_count=failed_count,
                    released_accounts=released_accounts,
                ),
                server_id=server_id,
                source_key=f"batch_traffic_release:{server_id if server_id is not None else 'global'}",
            )

        return released_count, failed_count

    async def release_account_traffic_suspension(
        self, user_id: int, server_id: int
    ) -> Literal["released", "skipped", "retryable_error"]:
        """短期延迟重试解除账期重置时遗留的超流停用状态并同步恢复外部媒体权限

        Args:
            user_id: Telegram 用户 ID。
            server_id: 目标媒体服务器 ID。

        Returns:
            ``"released"``、``"skipped"`` 或 ``"retryable_error"``。
        """
        scheduler = self._get_scheduler()
        unsuspended_payload: TrafficUnsuspendedPayload | None = None
        result_status: Literal["released", "skipped", "retryable_error"]
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            fresh_mu = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if fresh_mu is None:
                remove_account_lifecycle_jobs(scheduler, user_id, server_id)
                return "skipped"
            fresh_srv = await self.server_repo.get_by_id(server_id, fresh=True)
            if fresh_srv is None or not fresh_srv.is_enabled:
                remove_account_lifecycle_jobs(scheduler, user_id, server_id)
                return "skipped"

            now = self._now()
            was_suspended = bool(fresh_mu.is_traffic_suspended)
            was_banned = bool(fresh_mu.is_banned)
            # 重试登记后账号可能已再度耗尽当期流量，仅在仍满足释放条件时解除
            should_release, _ = self._should_release_suspension_locked(
                ConfigRepository.is_traffic_enabled_from_cache(), fresh_srv, fresh_mu
            )
            if was_suspended and not should_release:
                return "skipped"
            status = (
                await self._release_suspension_locked(
                    fresh_mu,
                    fresh_srv,
                    log_context="账期重置后延迟重试解除超流停用",
                )
            ).status
            if status == SuspensionStatus.CLEARED:
                await self.media_repo.session.commit()
                await self.media_repo.session.refresh(fresh_mu)
                schedule_account_lifecycle_jobs(scheduler, fresh_mu, now=now)
                if was_suspended:
                    unsuspended_payload = TrafficUnsuspendedPayload(
                        server_name=fresh_srv.name,
                        media_name=fresh_mu.media_name,
                        recovery_reason="cycle_reset",
                        next_reset_at=fresh_mu.next_reset_at,
                        still_expiry_banned=was_banned,
                        still_security_locked=fresh_mu.is_security_locked,
                        still_admin_suspended=bool(fresh_mu.is_admin_suspended),
                        economy=EffectiveEconomyContext.from_cache(fresh_srv),
                    )
                result_status = "released"
            elif status == SuspensionStatus.RETRYABLE_ERROR:
                return "retryable_error"
            else:
                return "skipped"

        if unsuspended_payload is not None:
            await self._emit_notification(
                unsuspended_payload,
                user_id=user_id,
                server_id=server_id,
                source_key=f"traffic_unsuspended:{user_id}:{server_id}:cycle_reset",
            )
        return result_status

    async def reset_account_traffic_cycle(
        self, user_id: int, server_id: int
    ) -> Literal["reset", "retry_unsuspend", "skipped"]:
        """执行单个媒体账号的准点月度账期重置并自注册下一次重置任务

        副作用：重置前先刷新 ``TrafficService`` 内存缓冲，随后按锚定自然月推进
        ``next_reset_at``、清零当期基础流量与预警标记（流量包余额不变），并在未处于
        过期封禁时恢复外部媒体服务器权限。若外部解除超流停用因临时故障失败，返回
        ``"retry_unsuspend"`` 以触发短期延迟解封重试。

        Args:
            user_id: Telegram 用户 ID。
            server_id: 目标媒体服务器 ID。

        Returns:
            ``"reset"``、``"retry_unsuspend"`` 或 ``"skipped"``。
        """
        await self.flush_pending_traffic()
        pending_notifications: list[PendingNotification] = []
        outcome: Literal["reset", "retry_unsuspend", "skipped"]
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            fresh_mu = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if fresh_mu is None:
                remove_account_lifecycle_jobs(self._get_scheduler(), user_id, server_id)
                return "skipped"
            fresh_srv = await self.server_repo.get_by_id(server_id, fresh=True)
            res = await self._reset_single_account_traffic_locked(
                fresh_mu,
                fresh_srv,
                self._now(),
                pending_notifications=pending_notifications,
            )
            outcome = "retry_unsuspend" if res == "reset_retry_unsuspend" else res

        await self._flush_pending_notifications(pending_notifications)
        return outcome

    async def reconcile_missed_traffic_resets(self) -> int:
        """兜底巡检遗漏的月度流量重置、残余超流停用释放及缺失生命周期任务补全

        Returns:
            本次成功重置账期或释放残余超流停用的账号数量。
        """
        await self.flush_pending_traffic()
        now = self._now()
        await self.media_repo.backfill_missing_billing_anchors(now=now)

        target_pairs = await self.media_repo.list_account_pairs()
        await self.media_repo.end_clean_read_tx()

        healed_count = 0
        scheduler = self._get_scheduler()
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
                if reset_done or unsuspended:
                    healed_count += 1

                if fresh_srv is not None and fresh_srv.is_enabled:
                    schedule_account_lifecycle_jobs(scheduler, fresh_mu, now=now)
                else:
                    remove_account_lifecycle_jobs(scheduler, uid, sid)

        await self._flush_pending_notifications(pending_notifications)
        return healed_count

    @staticmethod
    def _should_release_suspension_locked(
        global_traffic_on: bool,
        srv: ServerInstance | None,
        mu: MediaUser,
    ) -> tuple[bool, TrafficBalance]:
        """判断处于超流停用状态的账号在最新配置与额度下是否满足释放条件。

        Args:
            global_traffic_on: 全局流量总开关（``traffic:enable``）是否开启。
            srv: 所属媒体服务器实例（可为 ``None``）。
            mu: 目标媒体账号 ORM 对象。

        Returns:
            ``(should_release, balance)`` 二元组；当任一流量开关/自动停用门控关闭、
            所属服不限流或当期双池总剩余大于 0 时返回 ``True``。
        """
        bal = calculate_traffic_balances(
            srv.traffic_quota_bytes if srv else 0,
            mu.cycle_traffic_adjustment_bytes,
            mu.cycle_traffic_bytes,
            mu.traffic_pack_bytes,
        )
        srv_auto_suspend = bool(
            srv is not None
            and srv.is_enabled
            and srv.enable_traffic
            and srv.enable_traffic_auto_suspend
        )
        should_release = (
            (not global_traffic_on)
            or (not srv_auto_suspend)
            or (not bal.is_limited)
            or ((bal.total_remaining_bytes or 0) > 0)
        )
        return should_release, bal

    async def _release_suspension_locked(
        self,
        fresh_mu: MediaUser,
        fresh_srv: ServerInstance | None,
        *,
        log_context: str,
        treat_404_as_synced: bool = True,
    ) -> SuspensionRelease:
        """在账号锁内解除超流停用，规则见 :func:`release_traffic_suspension_locked`。"""
        return await release_traffic_suspension_locked(
            fresh_mu,
            fresh_srv,
            media_clients=self.media_clients,
            scheduler=self._get_scheduler(),
            log_context=log_context,
            treat_404_as_synced=treat_404_as_synced,
        )

    async def _reset_single_account_traffic_locked(
        self,
        fresh_mu: MediaUser,
        fresh_srv: ServerInstance | None,
        now: datetime,
        *,
        pending_notifications: list[PendingNotification] | None = None,
    ) -> Literal["reset", "reset_retry_unsuspend", "skipped"]:
        """在已持有账号串行锁的前提下执行单账号锚定月度流量清零与安全解封

        Args:
            fresh_mu: 锁内强制刷新的媒体账号对象。
            fresh_srv: 锁内强制刷新的服务器实例对象。
            now: 当前基准时间。
            pending_notifications: 可选收集锁外发射通知载荷的列表。

        Returns:
            ``"reset"`` 表示完成重置并无需解封重试；``"reset_retry_unsuspend"`` 表示已推进账期但
            外部解除超流停用暂失败需短期重试；``"skipped"`` 表示未到点或仅回填锚定基准。
        """
        scheduler = self._get_scheduler()
        srv_enabled = fresh_srv is not None and fresh_srv.is_enabled

        # 缺失锚定或周期边界的老账号先平滑补全后再按新边界调度，避免误清零
        if (
            fresh_mu.anchor_day is None
            or fresh_mu.cycle_started_at is None
            or fresh_mu.next_reset_at is None
        ):
            anchor_day, cycle_started_at, next_reset_at = backfill_billing_cycle(
                current_expires_at=fresh_mu.expires_at,
                anchor_day=fresh_mu.anchor_day,
                current_cycle_started_at=fresh_mu.cycle_started_at,
                current_next_reset_at=fresh_mu.next_reset_at,
                now=now,
            )
            fresh_mu.anchor_day = anchor_day
            fresh_mu.cycle_started_at = cycle_started_at
            fresh_mu.next_reset_at = next_reset_at
            await self.media_repo.session.commit()
            await self.media_repo.session.refresh(fresh_mu)
            if srv_enabled:
                schedule_account_lifecycle_jobs(scheduler, fresh_mu, now=now)
            return "skipped"

        if fresh_mu.next_reset_at > now:
            if srv_enabled:
                schedule_account_lifecycle_jobs(scheduler, fresh_mu, now=now)
            return "skipped"

        was_suspended = bool(fresh_mu.is_traffic_suspended)
        was_banned = bool(fresh_mu.is_banned)
        cleared_pack_bytes = max(0, int(fresh_mu.traffic_pack_bytes or 0))
        cleared_adjustment_bytes = int(fresh_mu.cycle_traffic_adjustment_bytes or 0)

        new_started_at, new_next_reset_at = resolve_anchored_cycle_window(
            now, fresh_mu.anchor_day, fresh_mu.next_reset_at
        )
        # 重置当期基础消耗、当期临时调额、当期流量包余额及预警标记；永久保留历史总流量与观影时长
        fresh_mu.cycle_traffic_bytes = 0
        fresh_mu.cycle_traffic_adjustment_bytes = 0
        fresh_mu.traffic_pack_bytes = 0
        fresh_mu.traffic_alert_80_sent = False
        fresh_mu.traffic_alert_100_sent = False
        fresh_mu.cycle_started_at = new_started_at
        fresh_mu.next_reset_at = new_next_reset_at

        unsuspend_status = (
            await self._release_suspension_locked(
                fresh_mu,
                fresh_srv,
                log_context="账期重置解除超流停用",
            )
        ).status

        await self.media_repo.session.commit()
        await self.media_repo.session.refresh(fresh_mu)
        if srv_enabled:
            schedule_account_lifecycle_jobs(scheduler, fresh_mu, now=now)

        if pending_notifications is not None and fresh_srv is not None:
            uid = int(fresh_mu.id)
            sid = int(fresh_mu.server_id)
            economy = EffectiveEconomyContext.from_cache(fresh_srv)
            # 当超流停用在本期重置时清除（即便账号仍处于过期封禁状态）也需明确告知已解除超流停用
            if was_suspended and unsuspend_status == SuspensionStatus.CLEARED:
                pending_notifications.append(
                    PendingNotification(
                        payload=TrafficUnsuspendedPayload(
                            server_name=fresh_srv.name,
                            media_name=fresh_mu.media_name,
                            recovery_reason="cycle_reset",
                            next_reset_at=fresh_mu.next_reset_at,
                            still_expiry_banned=was_banned,
                            still_security_locked=fresh_mu.is_security_locked,
                            still_admin_suspended=bool(fresh_mu.is_admin_suspended),
                            economy=economy,
                        ),
                        user_id=uid,
                        server_id=sid,
                        source_key=f"traffic_unsuspended:{uid}:{sid}:cycle_reset",
                    )
                )
            elif not was_suspended and not fresh_mu.is_admin_bound:
                pending_notifications.append(
                    PendingNotification(
                        payload=BillingCycleResetPayload(
                            server_name=fresh_srv.name,
                            media_name=fresh_mu.media_name,
                            reset_at=now,
                            next_reset_at=fresh_mu.next_reset_at,
                            cleared_pack_bytes=cleared_pack_bytes,
                            cleared_adjustment_bytes=cleared_adjustment_bytes,
                            new_quota_bytes=max(
                                0, int(fresh_srv.traffic_quota_bytes or 0)
                            ),
                            unsuspended_traffic=False,
                            economy=economy,
                        ),
                        user_id=uid,
                        server_id=sid,
                        source_key=f"billing_cycle_reset:{uid}:{sid}",
                    )
                )

        if unsuspend_status == SuspensionStatus.RETRYABLE_ERROR and srv_enabled:
            return "reset_retry_unsuspend"
        return "reset"

    async def _release_orphan_traffic_suspension_locked(
        self,
        fresh_mu: MediaUser,
        fresh_srv: ServerInstance | None,
    ) -> bool:
        """在锁内检查仍标记为超流停用的账号是否已拥有可用流量或已关停限流开关并安全释放

        Returns:
            成功清除了超流停用标记返回 ``True``，否则返回 ``False``。
        """
        if not fresh_mu.is_traffic_suspended:
            clear_traffic_unsuspend_job(
                self._get_scheduler(), int(fresh_mu.id), int(fresh_mu.server_id)
            )
            return False

        global_traffic_on = ConfigRepository.is_traffic_enabled_from_cache()
        should_release, bal = self._should_release_suspension_locked(
            global_traffic_on, fresh_srv, fresh_mu
        )
        if not should_release:
            return False

        sync_traffic_alert_flags(fresh_mu, bal)

        status = (
            await self._release_suspension_locked(
                fresh_mu,
                fresh_srv,
                log_context="兜底巡检解除残余超流停用",
            )
        ).status
        if status != SuspensionStatus.CLEARED:
            return False

        await self.media_repo.session.commit()
        return True

    async def _reconcile_account_traffic_step_locked(
        self,
        fresh_mu: MediaUser,
        fresh_srv: ServerInstance | None,
        now: datetime,
        scheduler: Any,
        *,
        pending_notifications: list[PendingNotification] | None = None,
    ) -> tuple[bool, bool]:
        """在已持有单账号锁时执行遗漏账期重置与残余超流释放对账，并在需要时登记解封重试。

        Returns:
            ``(reset_done, unsuspended_done)`` 二元组。
        """
        reset_done = False
        retry_unsuspend = False
        if fresh_mu.next_reset_at is None or fresh_mu.next_reset_at <= now:
            reset_status = await self._reset_single_account_traffic_locked(
                fresh_mu,
                fresh_srv,
                now,
                pending_notifications=pending_notifications,
            )
            reset_done = reset_status in ("reset", "reset_retry_unsuspend")
            retry_unsuspend = reset_status == "reset_retry_unsuspend"

        unsuspended = False
        if fresh_mu.is_traffic_suspended:
            was_banned = bool(fresh_mu.is_banned)
            unsuspended = await self._release_orphan_traffic_suspension_locked(
                fresh_mu, fresh_srv
            )
            if (
                unsuspended
                and pending_notifications is not None
                and fresh_srv is not None
            ):
                uid = int(fresh_mu.id)
                sid = int(fresh_mu.server_id)
                pending_notifications.append(
                    PendingNotification(
                        payload=TrafficUnsuspendedPayload(
                            server_name=fresh_srv.name,
                            media_name=fresh_mu.media_name,
                            recovery_reason="server_policy_change",
                            next_reset_at=fresh_mu.next_reset_at,
                            still_expiry_banned=was_banned,
                            still_security_locked=fresh_mu.is_security_locked,
                            still_admin_suspended=bool(fresh_mu.is_admin_suspended),
                            economy=EffectiveEconomyContext.from_cache(fresh_srv),
                        ),
                        user_id=uid,
                        server_id=sid,
                        source_key=f"traffic_unsuspended:{uid}:{sid}:orphan_release",
                    )
                )

        if retry_unsuspend and fresh_srv is not None and fresh_srv.is_enabled:
            schedule_traffic_unsuspend_retry(
                scheduler,
                int(fresh_mu.id),
                int(fresh_mu.server_id),
                run_date=now + timedelta(minutes=15),
            )
        return reset_done, unsuspended

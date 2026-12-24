"""手动续期与自动续期。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from loguru import logger

from clients.media_service import MediaService
from core.economy_policy import evaluate_traffic_pack_access, is_auto_renew_open
from core.media_utils import get_account_lock
from core.telegram_message import TelegramMessage
from core.time_utils import format_local
from models.orm import MediaUser, ScoreReason, ServerInstance
from models.protocols import User
from repositories.config_repo import ConfigRepository
from services.accounts.base import ADMIN_BOUND_REJECTION, PendingNotification
from services.accounts.traffic import AccountTraffic
from services.external_accounts import (
    compute_external_disabled_state,
    sync_external_disabled_state,
)
from services.job_schedule import (
    schedule_account_lifecycle_jobs,
    schedule_traffic_unsuspend_retry,
)
from services.notification_renderer import (
    AutoRenewSuccessPayload,
    EffectiveEconomyContext,
    SelfActionReceiptPayload,
)
from services.result import Result
from services.watch_time.renewal import evaluate_watch_time_renewal


class RenewalFailure(StrEnum):
    """续期扣分与延长阶段的失败原因"""

    INSUFFICIENT_SCORE = "insufficient_score"
    EXTERNAL_RESTORE = "external_restore"
    ACCOUNT_MISSING = "account_missing"


class RenewChannel(StrEnum):
    """续期通道枚举，区分激活码续期、时长保活免积分续期与积分扣费续期"""

    CODE = "code"
    WATCH_TIME = "watch_time"
    SCORE = "score"


@dataclass(slots=True, frozen=True)
class AutoRenewOutcome:
    """自动续期单账号执行结果，显式区分成功、续期通道、扣分、可重试故障与失败预警详情"""

    renewed: bool
    message: str
    retryable_error: bool = False
    expires_at: datetime | None = None
    channel: RenewChannel | None = None
    cost_score: int = 0
    failure_notifiable: bool = False
    required_score: int | None = None
    user_score: int | None = None
    watch_status_text: str = ""


# 到期准点复核允许的调度器短时唤醒漂移容差（防止毫秒级唤醒晚于 expires_at 误触发重锚与清空当期流量）
EXPIRY_RESCUE_JITTER_GRACE = timedelta(minutes=5)


class AccountRenewal(AccountTraffic):
    """以激活码、观看时长或积分延长账号有效期。"""

    async def renew(
        self,
        user_id: int,
        server_id: int,
        use_score: bool,
        *,
        emit_receipt: bool = True,
    ) -> Result:
        """按服务器有效自然月数与锚定自然月周期续期指定媒体账号

        优先判定时长保活资格（启用时长保活且本周期有效播放时长达标时免积分续期，
        不受积分续期开关或余额限制）；未达标或未开启保活时，回退至积分续期
        （全额扣分、纯门槛不打折）或激活码续期通道。
        副作用：必要时恢复外部媒体服务器启用状态、按需扣减用户积分、延长锚定周期并清零本期保活时长。

        Args:
            user_id: Telegram 用户 ID
            server_id: 目标媒体服务器 ID
            use_score: 保留既有方法签名以兼容全部调用方；``True`` 表示自助续期
                （优先走时长保活，不满足时回退积分扣费），``False`` 表示激活码兑换续期
            emit_receipt: 是否通过统一通知管线发射脱敏自助回执（由同步敏感弹窗通道调用时可置 ``False``）。

        Returns:
            续期操作结果 ``Result``，携带成功状态与通知文案
        """
        await self.flush_pending_traffic()
        pending_notifications: list[PendingNotification] = []
        result_obj: Result | None = None
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            media_user = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if media_user is None:
                return Result(False, "您尚未注册，请先注册后再续期。")
            if media_user.is_admin_bound:
                return Result(False, ADMIN_BOUND_REJECTION)

            server = await self.server_repo.get_by_id(server_id, fresh=True)
            if not server:
                return Result(False, "服务器配置已失效。")

            wt_status = evaluate_watch_time_renewal(
                server,
                media_user,
                global_watch_time_enabled=await self.config_repo.is_watch_time_enabled(),
            )
            if not use_score:
                renew_channel = RenewChannel.CODE
            elif wt_status.is_eligible:
                # 达标保活续期完全独立于积分开关与余额，且遵循 ADR-0001 绝不向钱包发分
                renew_channel = RenewChannel.WATCH_TIME
            else:
                renew_channel = RenewChannel.SCORE
                allowed, reason = await self.config_repo.check_points_feature(
                    ConfigRepository.KEY_ENABLE_POINTS_RENEW
                )
                if not allowed:
                    return Result(False, reason)

            client = self.media_clients.get(server_id)
            if not client:
                return Result(
                    False,
                    TelegramMessage.render_markdown(t"客户端未运行: {server.name}"),
                )

            media_info, _ = await self._fetch_external_user(client, media_user.media_id)
            if media_info is None:
                return Result(False, "续期失败，无法获取您的账户信息，请联系管理员。")

            now = self._now()
            policy_cfg = await self.config_repo.get_policy_config()
            renew_advance_days = policy_cfg["account_renew_advance_days"]
            if media_user.expires_at > now + timedelta(days=renew_advance_days):
                return Result(
                    False,
                    f"续期失败，您的账户有效期还有 {(media_user.expires_at - now).days} 天，无需续期。",
                )

            renew_score = 0
            if renew_channel == RenewChannel.SCORE:
                user = await self.telegram_repo.get_or_create(user_id)
                # 纯门槛不按观看时长折算；若当前开启续期积分限时折扣则按折后积分计费
                renew_score = max(
                    0, int(await self.telegram_repo.get_renew_score(scope="renew"))
                )
                if user.score < renew_score:
                    return self._insufficient_renew_score(renew_score)

            extended = await self._charge_and_extend_locked(
                media_user=media_user,
                server=server,
                client=client,
                media_info=media_info,
                cost=renew_score,
                now=now,
                cycle_now=now,
                action_label="续期",
                pending_notifications=pending_notifications,
            )
            if extended == RenewalFailure.INSUFFICIENT_SCORE:
                result_obj = self._insufficient_renew_score(renew_score)
            elif isinstance(extended, RenewalFailure):
                result_obj = Result(
                    False, "续期失败，恢复媒体账号状态时出错，请联系管理员。"
                )
            else:
                media_user = extended
                if emit_receipt:
                    pending_notifications.append(
                        PendingNotification(
                            payload=SelfActionReceiptPayload(
                                action_type="renew",
                                server_name=server.name,
                                media_name=media_user.media_name,
                                expires_at=media_user.expires_at,
                                cost_score=(
                                    renew_score
                                    if renew_channel == RenewChannel.SCORE
                                    else 0
                                ),
                                economy=EffectiveEconomyContext.from_cache(server),
                            ),
                            user_id=user_id,
                            server_id=server_id,
                            source_key=f"self_renew:{user_id}:{server_id}",
                        )
                    )

                expires_str = format_local(media_user.expires_at, "%Y-%m-%d %H:%M:%S")
                suspension_note = ""
                if media_user.is_admin_suspended:
                    suspension_note = (
                        "（提示：账号仍处于管理员停用状态，请联系管理员恢复使用）"
                    )
                elif media_user.is_security_locked:
                    suspension_note = (
                        "（提示：账号仍处于安全锁定状态，请重置密码以恢复使用）"
                    )
                elif media_user.is_traffic_suspended:
                    points_pack_ok = await self.config_repo.is_points_feature_enabled(
                        ConfigRepository.KEY_ENABLE_POINTS_TRAFFIC_PACK
                    )
                    pack_open, _ = evaluate_traffic_pack_access(
                        server,
                        points_pack_allowed=points_pack_ok,
                        points_pack_reason="",
                        global_traffic_enabled=await self.config_repo.is_traffic_enabled(),
                    )
                    suspension_note = (
                        "（提示：账号当前仍处于超流停用状态，兑换流量包或等待账期重置后可恢复播放）"
                        if pack_open
                        else "（提示：账号当前仍处于超流停用状态，请等待账期重置或联系管理员调整配额后恢复播放）"
                    )
                if renew_channel == RenewChannel.WATCH_TIME:
                    points_enabled = ConfigRepository.is_points_enabled_from_cache()
                    wt_tag = "时长保活免积分" if points_enabled else "时长保活自动续期"
                    result_obj = Result(
                        True,
                        TelegramMessage.render_markdown(
                            t"续期成功（{wt_tag}），您的 {server.name} 媒体账号已延长至 {expires_str}。{suspension_note}"
                        ),
                    )
                else:
                    result_obj = Result(
                        True,
                        TelegramMessage.render_markdown(
                            t"续期成功，您的 {server.name} 媒体账号已延长至 {expires_str}。{suspension_note}"
                        ),
                    )

        # 无论续期最终是否成功，只要前置账期重置/解封已提交，必须在锁外发送对应已生效通知
        await self._flush_pending_notifications(pending_notifications)
        assert result_obj is not None
        return result_obj

    async def try_auto_renew_account(
        self,
        user_id: int,
        server_id: int,
        *,
        anchor_rescue_grace: timedelta = EXPIRY_RESCUE_JITTER_GRACE,
    ) -> AutoRenewOutcome:
        """尝试在媒体账号到达有效期时，按服务器当前准许的条件执行自动续期

        仅当用户已开启 ``auto_renew``、未处于过期封禁、且已到达有效期（``expires_at <= now``）
        时执行：优先判定服务器时长保活资格（达标则 0 积分免费续期）；若未开放或未达标且全局积分续期
        生效，则原子校验并扣减 ``renew_score`` 后自动续期。外部核验成功前绝不扣分。

        Args:
            user_id: Telegram 用户 ID
            server_id: 目标媒体服务器 ID
            anchor_rescue_grace: 到期边界自动续期允许的调度唤醒容差；在
                ``expires_at <= now <= expires_at + anchor_rescue_grace`` 范围内仍按
                ``expires_at`` 顺推自然月，避免极短唤醒延迟误重锚 ``anchor_day``。

        Returns:
            结构化 ``AutoRenewOutcome``，包含续期成功标志、通道、消耗积分及临时通信异常 ``retryable_error`` 标志
        """
        await self.flush_pending_traffic()
        pending_notifications: list[PendingNotification] = []
        auto_success_payload: AutoRenewSuccessPayload | None = None
        outcome: AutoRenewOutcome | None = None
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            media_user = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if media_user is None:
                return AutoRenewOutcome(False, "媒体账号不存在")
            if media_user.is_admin_bound:
                return AutoRenewOutcome(False, ADMIN_BOUND_REJECTION)
            if media_user.is_banned:
                return AutoRenewOutcome(False, "媒体账号已处于过期封禁状态")
            if not media_user.auto_renew:
                return AutoRenewOutcome(False, "用户未开启自动续期")

            now = self._now()
            if media_user.expires_at > now:
                return AutoRenewOutcome(False, "账号尚未到达有效期")

            server = await self.server_repo.get_by_id(server_id, fresh=True)
            if not server or not server.is_enabled:
                return AutoRenewOutcome(False, "服务器不存在或已停用")

            wt_status = evaluate_watch_time_renewal(
                server,
                media_user,
                global_watch_time_enabled=await self.config_repo.is_watch_time_enabled(),
            )
            (
                points_renew_open,
                points_renew_reason,
            ) = await self.config_repo.check_points_feature(
                ConfigRepository.KEY_ENABLE_POINTS_RENEW
            )

            renew_score = 0
            if wt_status.is_eligible:
                renew_channel = RenewChannel.WATCH_TIME
            elif points_renew_open:
                renew_channel = RenewChannel.SCORE
                tg_user = await self.telegram_repo.get_or_create(user_id)
                renew_score = max(
                    0, int(await self.telegram_repo.get_renew_score(scope="renew"))
                )
                if tg_user.score < renew_score:
                    return AutoRenewOutcome(
                        False,
                        f"自动续期积分不足，需要 {renew_score} 积分（当前 {tg_user.score}）",
                        failure_notifiable=True,
                        required_score=renew_score,
                        user_score=int(tg_user.score),
                        watch_status_text=wt_status.status_text
                        if wt_status.is_open
                        else "",
                    )
            else:
                reason = (
                    wt_status.status_text if wt_status.is_open else points_renew_reason
                )
                return AutoRenewOutcome(
                    False,
                    f"未满足自动续期条件：{reason}",
                    failure_notifiable=True,
                    watch_status_text=wt_status.status_text
                    if wt_status.is_open
                    else "",
                )

            client = self.media_clients.get(server_id)
            if not client:
                return AutoRenewOutcome(
                    False, f"客户端未运行: {server.name}", retryable_error=True
                )

            media_info, is_retryable = await self._fetch_external_user(
                client, media_user.media_id
            )
            if media_info is None:
                return AutoRenewOutcome(
                    False,
                    "自动续期获取外部媒体账号失败",
                    retryable_error=is_retryable,
                )

            effective_cycle_now = now
            if (
                anchor_rescue_grace > timedelta(0)
                and media_user.expires_at
                <= now
                <= media_user.expires_at + anchor_rescue_grace
            ):
                # 调度器准点触发可能晚于 expires_at 数毫秒至数秒；在容差窗内仍视同到期边界未越界，
                # 保留原 anchor_day（例如 31 日）并避免误清空尚在进行中的流量周期
                effective_cycle_now = media_user.expires_at

            # 若 expires_at == next_reset_at 同刻到期自动续期，会先结清当期流量重置并按需解除超流停用
            extended = await self._charge_and_extend_locked(
                media_user=media_user,
                server=server,
                client=client,
                media_info=media_info,
                cost=renew_score,
                now=now,
                cycle_now=effective_cycle_now,
                action_label="自动续期",
                pending_notifications=pending_notifications,
            )
            remaining_score: int | None = None
            if renew_channel == RenewChannel.SCORE and renew_score > 0:
                tg_after = await self.telegram_repo.get_by_id(user_id)
                remaining_score = int(tg_after.score) if tg_after is not None else None

            if extended == RenewalFailure.INSUFFICIENT_SCORE:
                outcome = AutoRenewOutcome(
                    False,
                    f"自动续期失败，积分余额不足 {renew_score}",
                    failure_notifiable=True,
                    required_score=renew_score,
                    user_score=remaining_score or 0,
                    watch_status_text=wt_status.status_text
                    if wt_status.is_open
                    else "",
                )
            elif extended == RenewalFailure.ACCOUNT_MISSING:
                outcome = AutoRenewOutcome(False, "媒体账号不存在")
            elif isinstance(extended, RenewalFailure):
                outcome = AutoRenewOutcome(
                    False, "自动续期恢复外部媒体账号状态失败", retryable_error=True
                )
            else:
                media_user = extended
                server_name = str(server.name)
                media_name = str(media_user.media_name)
                new_expires_at = media_user.expires_at
                economy = EffectiveEconomyContext.from_cache(server)
                auto_success_payload = AutoRenewSuccessPayload(
                    server_name=server_name,
                    media_name=media_name,
                    expires_at=new_expires_at,
                    renew_channel=(
                        "watch_time"
                        if renew_channel == RenewChannel.WATCH_TIME
                        else "points"
                    ),
                    cost_score=renew_score,
                    remaining_score=remaining_score,
                    is_traffic_suspended=bool(media_user.is_traffic_suspended),
                    economy=economy,
                )
                exp_str = format_local(new_expires_at, "%Y-%m-%d %H:%M:%S")
                channel_desc = (
                    "有效播放时长"
                    if renew_channel == RenewChannel.WATCH_TIME
                    else f"消耗 {renew_score} 积分"
                )
                logger.info(
                    "自动续期成功: user_id={}, server_id={}, channel={}, cost={}, expires_at={}",
                    user_id,
                    server_id,
                    renew_channel.value,
                    renew_score,
                    exp_str,
                )
                outcome = AutoRenewOutcome(
                    True,
                    f"已通过{channel_desc}自动续期至 {exp_str}",
                    expires_at=new_expires_at,
                    channel=renew_channel,
                    cost_score=renew_score,
                )

        # 前置到期账期重置已落库时，即使后续外部恢复或扣分失败，也必须在锁外发送已生效通知
        await self._flush_pending_notifications(pending_notifications)
        if auto_success_payload is not None:
            await self._emit_notification(
                auto_success_payload,
                user_id=user_id,
                server_id=server_id,
                source_key=f"auto_renew_success:{user_id}:{server_id}",
            )
        assert outcome is not None
        return outcome

    async def process_auto_renewals(self) -> int:
        """批量扫描已到达有效期且开启自动续期的媒体账号并按服务器准许条件续期

        Returns:
            本次成功完成自动续期的账号数量
        """
        deadline = self._now()
        candidates = await self.media_repo.find_auto_renew_candidates(deadline)
        # 仅提取主键标量，使逐账号进入锁内执行 end_clean_read_tx() + fresh=True 重查时不受此前 ORM 实例或读快照牵连
        target_pairs = [(mu.id, mu.server_id) for mu in candidates]
        renewed_count = 0
        for uid, sid in target_pairs:
            outcome = await self.try_auto_renew_account(
                uid, sid, anchor_rescue_grace=EXPIRY_RESCUE_JITTER_GRACE
            )
            if outcome.renewed:
                renewed_count += 1
        return renewed_count

    async def toggle_auto_renew(
        self, user_id: int, server_id: int, enabled: bool | None = None
    ) -> Result:
        """切换或设置指定媒体账号的用户可控自动续期开关

        Args:
            user_id: Telegram 用户 ID
            server_id: 目标媒体服务器 ID
            enabled: 指定目标状态；传入 ``None`` 时在当前布尔值上取反

        Returns:
            包含最新 ``auto_renew`` 状态与提示文案的 ``Result`` 对象
        """
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            media_user = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if media_user is None:
                return Result(False, "您尚未注册，请先注册后再设置自动续期。")
            if media_user.is_admin_bound:
                return Result(False, ADMIN_BOUND_REJECTION)

            server = await self.server_repo.get_by_id(server_id, fresh=True)
            if not server:
                return Result(False, "服务器配置已失效。")

            target_state = (not media_user.auto_renew) if enabled is None else enabled
            wt_status = evaluate_watch_time_renewal(
                server,
                media_user,
                global_watch_time_enabled=await self.config_repo.is_watch_time_enabled(),
            )
            points_renew_open = await self.config_repo.is_points_feature_enabled(
                ConfigRepository.KEY_ENABLE_POINTS_RENEW
            )
            auto_open = is_auto_renew_open(
                server,
                watch_time_renewal_open=wt_status.is_open,
                points_renew_open=points_renew_open,
            )

            # 仅开启时要求服务器至少开放一种自动续期条件；关闭开关始终放行，以便历史用户可随时退订
            if target_state and not auto_open:
                if not server.is_enabled:
                    return Result(False, "当前服务器已停用，暂不支持开启自动续期。")
                if ConfigRepository.is_points_enabled_from_cache():
                    return Result(
                        False,
                        "当前服务器未开放可自动触发的续期条件（时长保活与积分续期均未生效）。",
                    )
                return Result(
                    False,
                    "当前服务器未开放可自动触发的续期条件（请先开启有效播放时长保活续期）。",
                )

            media_user = await self.media_repo.set_auto_renew(media_user, target_state)

            if not target_state:
                msg = "已关闭自动续期。"
            elif wt_status.is_open and points_renew_open:
                msg = "已开启自动续期：到达有效期时将优先尝试时长免分续期，未达标时自动消耗积分续期。"
            elif wt_status.is_open:
                msg = (
                    "已开启自动续期：到达有效期且本周期观看度达 100% 时将自动免积分续期。"
                    if ConfigRepository.is_points_enabled_from_cache()
                    else "已开启自动续期：到达有效期且本周期观看度达 100% 时将自动免费续期。"
                )
            else:
                renew_score = max(
                    0, int(await self.telegram_repo.get_renew_score(scope="renew"))
                )
                msg = f"已开启自动续期：到达有效期时将自动消耗 {renew_score} 积分续期。"

            return Result(True, msg, extra_data={"auto_renew": target_state})

    async def _charge_and_extend_locked(
        self,
        *,
        media_user: MediaUser,
        server: ServerInstance,
        client: MediaService,
        media_info: User,
        cost: int,
        now: datetime,
        cycle_now: datetime,
        action_label: str,
        pending_notifications: list[PendingNotification],
    ) -> MediaUser | RenewalFailure:
        """在账号锁内完成续期：结清到点重置、原子扣分、恢复外部账号、延长周期并重排调度。

        先扣分再调用外部接口，扣分以数据库条件更新保证并发续期多台服务器时不会透支；
        其后任一步失败都会全额退回积分。

        Args:
            media_user: 账号锁内的最新媒体账号。
            server: 所属服务器实例。
            client: 媒体服务器客户端。
            media_info: 外部账号当前信息，用于判断是否需要解除禁用。
            cost: 本次消耗积分，``0`` 表示免积分通道。
            now: 当前时间，用于调度。
            cycle_now: 续期周期基准时间（到期边界抢救时可能回齐至 ``expires_at``）。
            action_label: 日志场景前缀。
            pending_notifications: 收集需在锁外发射的通知。

        Returns:
            成功时返回更新后的 ``MediaUser``，否则返回失败原因；失败后会话对象可能已过期，
            调用方不得再读取传入的 ORM 对象。
        """
        user_id, server_id = media_user.id, media_user.server_id
        expiry_months = self._get_server_expiry_months(server)
        server_name = server.name
        server_enabled = bool(server.is_enabled)
        was_suspended_only = (
            bool(media_user.is_traffic_suspended) and not media_user.is_banned
        )

        # 先结清已到点的上期流量账期与超流解封，避免新周期吞掉重置
        (
            media_user,
            retry_unsuspend,
        ) = await self._settle_due_traffic_reset_before_renewal_locked(
            media_user,
            server,
            now=now,
            effective_cycle_now=cycle_now,
            pending_notifications=pending_notifications,
        )
        already_restored = was_suspended_only and not media_user.is_traffic_suspended

        if cost > 0 and not await self.telegram_repo.deduct_score_if_sufficient(
            user_id, cost, reason=ScoreReason.RENEW, detail=server_name
        ):
            return RenewalFailure.INSUFFICIENT_SCORE

        failure: RenewalFailure | None = None
        try:
            fresh = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if fresh is None:
                failure = RenewalFailure.ACCOUNT_MISSING
            elif (
                not already_restored
                and await self._restore_external_if_disabled(
                    client=client,
                    media_info=media_info,
                    media_user=fresh,
                    action_label=action_label,
                )
                is not None
            ):
                failure = RenewalFailure.EXTERNAL_RESTORE
            else:
                media_user = await self.media_repo.extend_anchored_cycle(
                    fresh, expiry_months, now=cycle_now
                )
        except Exception:
            await self.media_repo.session.rollback()
            if cost > 0:
                await self.telegram_repo.update_score(
                    user_id, cost, reason=ScoreReason.RENEW, detail=server_name
                )
            raise
        if failure is not None:
            if cost > 0:
                await self.telegram_repo.update_score(
                    user_id, cost, reason=ScoreReason.RENEW, detail=server_name
                )
            return failure

        scheduler = self._get_scheduler()
        schedule_account_lifecycle_jobs(scheduler, media_user, now=now)
        if retry_unsuspend and server_enabled:
            schedule_traffic_unsuspend_retry(
                scheduler,
                user_id,
                server_id,
                run_date=now + timedelta(minutes=15),
            )
        return media_user

    @staticmethod
    def _insufficient_renew_score(cost: int) -> Result:
        return Result(False, f"续期失败，您的积分不足，续期需要 {cost} 积分。")

    async def _restore_external_if_disabled(
        self,
        *,
        client: MediaService,
        media_info: User,
        media_user: MediaUser,
        action_label: str,
    ) -> Exception | None:
        """在续期解除过期封禁时，按组合状态同步外部禁用态

        仅当解除过期封禁后账号不再因超流停用或安全锁定而需要禁用时才在媒体服真正解封；
        否则绝不误放，并在外部未禁用时补齐禁用状态。

        Args:
            client: 媒体服务器客户端适配器
            media_info: 已获取的外部媒体用户信息
            media_user: 本地媒体账号 ORM 对象
            action_label: 日志场景前缀（如 ``续期`` / ``自动保活``）

        Returns:
            恢复成功或无需恢复时返回 ``None``；外部调用失败时返回异常对象供调用方中止或重试
        """
        is_policy_disabled = bool(media_info.Policy and media_info.Policy.IsDisabled)
        target_disabled = compute_external_disabled_state(
            is_banned=False,
            is_traffic_suspended=bool(media_user.is_traffic_suspended),
            is_security_locked=media_user.is_security_locked,
            is_admin_suspended=bool(media_user.is_admin_suspended),
        )
        if not target_disabled and not (is_policy_disabled or media_user.is_banned):
            return None
        if target_disabled and is_policy_disabled:
            return None
        outcome = await sync_external_disabled_state(
            client,
            media_id=media_user.media_id,
            target_disabled=target_disabled,
            log_context=(
                f"{action_label}维持外部禁用态"
                if target_disabled
                else f"{action_label}恢复媒体账号"
            ),
            user_id=media_user.id,
            server_id=media_user.server_id,
        )
        return outcome.error

    async def _settle_due_traffic_reset_before_renewal_locked(
        self,
        media_user: MediaUser,
        server: ServerInstance,
        *,
        now: datetime,
        effective_cycle_now: datetime,
        pending_notifications: list[PendingNotification] | None = None,
    ) -> tuple[MediaUser, bool]:
        """在续期或自动续期推进周期前，先结清已到点的月度流量重置

        当 ``expires_at == next_reset_at`` 同刻触发续期，或过期补续时原账期重置点已过，
        先执行该期流量重置与安全解封，避免 ``extend_anchored_cycle`` 将重置时间推进到下月
        而吞掉当期清零与超流解封。

        Args:
            media_user: 账号互斥锁内最新媒体账号 ORM 对象。
            server: 所属服务器实例配置。
            now: 当前实际时间。
            effective_cycle_now: 续期周期基准时间（抖动抢救时可能回齐至 ``expires_at``）。
            pending_notifications: 可选收集锁外发射通知载荷的列表。

        Returns:
            ``(媒体账号 ORM 对象, 是否需要调度超流解封延迟重试)`` 二元组。
        """
        if media_user.next_reset_at is None or media_user.next_reset_at > now:
            return media_user, False
        reset_now = (
            effective_cycle_now
            if media_user.next_reset_at <= effective_cycle_now
            else now
        )
        reset_res = await self._reset_single_account_traffic_locked(
            media_user,
            server,
            reset_now,
            pending_notifications=pending_notifications,
        )
        return media_user, reset_res == "reset_retry_unsuspend"

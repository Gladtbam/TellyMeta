"""社区通用四类真实资产资格评估与发奖底座（供幸运签到与限时小游戏复用）。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from random import choice, choices, randint
from typing import Any, Literal

from fastapi import FastAPI
from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from core.economy_policy import (
    LuckyRewardCategory,
    TrafficBalance,
    calculate_traffic_balances,
    calculate_traffic_pack_unit_bytes,
    expiry_target_tier,
    is_traffic_quota_limited,
    select_priority_bucket,
    sync_traffic_alert_flags,
    traffic_target_tier,
)
from core.media_utils import get_account_lock
from core.scheduler_jobs import (
    clear_traffic_unsuspend_job,
    schedule_account_lifecycle_jobs,
    schedule_traffic_unsuspend_retry,
)
from core.time_utils import format_local, utc_now
from models.nginx import format_traffic_bytes
from models.orm import MediaUser, RegistrationMode, ServerInstance, ServerType
from repositories.code_repo import CodeRepository
from repositories.config_repo import ConfigRepository
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.media_service import (
    MediaService,
    compute_external_disabled_state,
    sync_external_disabled_state,
)
from services.notification_renderer import ExternalServerErrorPayload
from services.notification_service import NotificationService
from services.traffic_service import flush_app_traffic


@dataclass(frozen=True, slots=True)
class RewardOption:
    """通用社区奖池单条候选奖励定义（权重与发放参数）。"""

    category: LuckyRewardCategory
    weight: int
    label: str
    points_min: int = 0
    points_max: int = 0
    code_type: Literal["signup", "renew"] | None = None
    extend_days: int = 0
    traffic_pack_ratio: float = 0.0
    tag: str = ""


@dataclass(slots=True)
class UserRewardEligibility:
    """单个 Telegram 用户在当前系统生效态下的四类资产资格快照。"""

    user_id: int
    points_enabled: bool
    signup_servers: list[ServerInstance]
    renew_code_targets: list[tuple[int, int, datetime, bool, str]]
    extend_targets: list[tuple[int, int, datetime, bool, str]]
    traffic_targets: list[tuple[int, int, bool, TrafficBalance, str]]
    now: datetime
    renew_advance_days: int

    def is_option_eligible(self, option: RewardOption) -> bool:
        """判断单条奖励候选在当前系统开关与用户账号条件下是否可入池。"""
        if option.weight <= 0:
            return False
        if option.category == LuckyRewardCategory.POINTS:
            return self.points_enabled and max(option.points_min, option.points_max) > 0
        if option.category == LuckyRewardCategory.CODE:
            if option.code_type == "signup":
                return bool(self.signup_servers)
            if option.code_type == "renew":
                return bool(self.renew_code_targets)
            return False
        if option.category == LuckyRewardCategory.EXTEND:
            return option.extend_days > 0 and bool(self.extend_targets)
        if option.category == LuckyRewardCategory.TRAFFIC:
            return option.traffic_pack_ratio > 0 and bool(self.traffic_targets)
        return False

    def filter_options(self, options: Sequence[RewardOption]) -> list[RewardOption]:
        """按当前用户与系统资格过滤候选奖励列表，仅保留可发放项。"""
        return [opt for opt in options if self.is_option_eligible(opt)]


@dataclass(slots=True)
class GrantedReward:
    """单次社区奖励发放结果（包含脱敏群播报摘要与可选敏感激活码信息）。"""

    granted: bool
    empty_pool: bool = False
    category: LuckyRewardCategory | None = None
    label: str = ""
    points_delta: int = 0
    code_id: int | None = None
    code_value: str | None = None
    code_type: Literal["signup", "renew"] | None = None
    code_expires_at: datetime | None = None
    server_id: int | None = None
    server_name: str = ""
    media_id: str = ""
    media_name: str = ""
    extend_days: int = 0
    new_expires_at: datetime | None = None
    traffic_added_bytes: int = 0
    traffic_pack_total_bytes: int = 0
    next_reset_at: datetime | None = None
    unsuspended: bool = False
    still_banned: bool = False
    still_traffic_suspended: bool = False
    retry_scheduled: bool = False
    summary_text: str = ""
    upstream_error: bool = False


class CommunityRewardService:
    """通用四类真实资产资格评估与发奖服务。

    严格遵守 ADR-0002（超流停用与过期封禁双状态隔离）与 ADR-0004（三体系独立启停与流量包当期清零），
    供幸运签到、聊天掉落与限时小游戏共同复用。
    """

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        """初始化通用社区发奖服务及关联仓储。

        Args:
            app: FastAPI 应用实例，用于读取媒体客户端映射、调度器与通知管线。
            session: 当前异步数据库会话。
        """
        self.app = app
        self.session = session
        self.telegram_repo = TelegramRepository(session)
        self.config_repo = ConfigRepository(session)
        self.media_repo = MediaRepository(session)
        self.code_repo = CodeRepository(session)
        self.server_repo = ServerRepository(session)
        self.media_clients: dict[int, MediaService] = (
            getattr(getattr(app, "state", None), "media_clients", None) or {}
        )

    async def _emit_upstream_ops_alert(
        self,
        *,
        server: ServerInstance,
        operation: str,
        error_message: str,
        source_key: str,
    ) -> None:
        """当上游媒体服延寿或解封失败时发出带冷却去重的运维告警，不抛出次生异常。"""
        try:
            payload = ExternalServerErrorPayload(
                server_name=str(server.name),
                server_type=str(server.server_type or "media"),
                operation=operation,
                error_message=error_message,
            )
            await NotificationService(self.app).emit(
                payload,
                server_id=server.id,
                source_key=source_key,
                session=self.session,
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                "发送发奖上游运维告警失败: server_id={}, op={}, err={}",
                server.id,
                operation,
                exc,
            )

    async def has_any_system_reward_available(
        self, options: Sequence[RewardOption]
    ) -> bool:
        """判断在当前系统开关与服务器启用状态下是否存在至少一项可能发放的奖励。

        用于聊天掉落与限时小游戏判断模块整体是否具备有效奖池（ADR-0004）。

        Args:
            options: 后台配置的奖励池候选列表。

        Returns:
            至少有一项权重 > 0 且满足系统级前置条件时返回 ``True``，否则返回 ``False``。
        """
        active_options = [opt for opt in options if opt.weight > 0]
        if not active_options:
            return False

        points_enabled = await self.config_repo.is_points_enabled()
        if any(
            opt.category == LuckyRewardCategory.POINTS
            and max(opt.points_min, opt.points_max) > 0
            for opt in active_options
        ) and points_enabled:
            return True

        enabled_servers = await self.server_repo.get_all_enabled()
        media_servers = [
            srv
            for srv in enabled_servers
            if srv.id is not None
            and srv.server_type in (ServerType.EMBY, ServerType.JELLYFIN)
        ]
        if not media_servers:
            return False

        global_traffic_on = await self.config_repo.is_traffic_enabled()
        for opt in active_options:
            if opt.category == LuckyRewardCategory.CODE:
                if opt.code_type == "signup" and any(
                    srv.id in self.media_clients
                    and srv.registration_mode == RegistrationMode.DEFAULT
                    for srv in media_servers
                ):
                    return True
                if opt.code_type == "renew" and any(
                    srv.id in self.media_clients for srv in media_servers
                ):
                    return True
            elif (
                (opt.category == LuckyRewardCategory.EXTEND and opt.extend_days > 0)
                or (
                    opt.category == LuckyRewardCategory.TRAFFIC
                    and opt.traffic_pack_ratio > 0
                    and any(
                        is_traffic_quota_limited(global_traffic_on, srv)
                        for srv in media_servers
                    )
                )
            ):
                return True
        return False

    async def collect_eligibility(
        self,
        user_id: int,
        target_pairs: list[tuple[int, int]] | None = None,
        *,
        now: datetime | None = None,
    ) -> UserRewardEligibility:
        """收集指定 Telegram 用户在当前系统生效态下的四类资产资格快照。

        Args:
            user_id: Telegram 用户 ID。
            target_pairs: 可选的预先提取媒体账号主键对 ``[(user_id, server_id), ...]``；
                缺省时自动从数据库查询该用户全部媒体账号。
            now: 可选当前 UTC 时间（用于测试注入）。

        Returns:
            过滤与刷盘后的 ``UserRewardEligibility`` 快照。
        """
        resolved_now = now or utc_now()
        if target_pairs is None:
            rows = (
                await self.session.execute(
                    select(MediaUser.id, MediaUser.server_id).where(
                        MediaUser.id == user_id
                    )
                )
            ).all()
            resolved_pairs = [(int(r[0]), int(r[1])) for r in rows]
        else:
            resolved_pairs = list(target_pairs)

        points_enabled = await self.config_repo.is_points_enabled()
        enabled_servers = await self.server_repo.get_all_enabled()
        enabled_media_servers: dict[int, ServerInstance] = {
            int(s.id): s
            for s in enabled_servers
            if s.id is not None
            and s.server_type in (ServerType.EMBY, ServerType.JELLYFIN)
        }
        registered_server_ids = {sid for _, sid in resolved_pairs}

        # 注册码仅面向用户尚未注册且处于 DEFAULT（积分与激活码注册）模式的已连接媒体服务器
        signup_servers = [
            srv
            for sid, srv in enabled_media_servers.items()
            if sid in self.media_clients
            and srv.registration_mode == RegistrationMode.DEFAULT
            and sid not in registered_server_ids
        ]

        global_traffic_on = await self.config_repo.is_traffic_enabled()
        policy_cfg = await self.config_repo.get_policy_config()
        renew_advance_days = int(policy_cfg["account_renew_advance_days"])

        has_potential_traffic = any(
            is_traffic_quota_limited(global_traffic_on, enabled_media_servers.get(sid))
            for _, sid in resolved_pairs
        )
        # 在评估账号流量余额及优先级梯队前先刷盘内存缓冲，确保用量准确
        if has_potential_traffic:
            await flush_app_traffic(self.app)

        renew_code_targets: list[tuple[int, int, datetime, bool, str]] = []
        extend_targets: list[tuple[int, int, datetime, bool, str]] = []
        traffic_targets: list[tuple[int, int, bool, TrafficBalance, str]] = []

        for uid, sid in resolved_pairs:
            srv = enabled_media_servers.get(sid)
            if srv is None:
                continue
            mu = await self.media_repo.get_by_id(uid, sid, fresh=True)
            if mu is None:
                continue
            srv_name = str(srv.name)
            if sid in self.media_clients:
                renew_code_targets.append(
                    (uid, sid, mu.expires_at, bool(mu.is_banned), srv_name)
                )
            # 若账号仅因过期封禁且需外部解封，必须保证所属服务器客户端已连接才纳入直接延寿候选
            needs_external_unban = bool(
                mu.is_banned or mu.delete_at is not None
            ) and not bool(mu.is_traffic_suspended)
            if not needs_external_unban or sid in self.media_clients:
                extend_targets.append(
                    (uid, sid, mu.expires_at, bool(mu.is_banned), srv_name)
                )
            if is_traffic_quota_limited(global_traffic_on, srv):
                bal = calculate_traffic_balances(
                    srv.traffic_quota_bytes,
                    mu.cycle_traffic_adjustment_bytes,
                    mu.cycle_traffic_bytes,
                    mu.traffic_pack_bytes,
                )
                traffic_targets.append(
                    (uid, sid, bool(mu.is_traffic_suspended), bal, srv_name)
                )

        return UserRewardEligibility(
            user_id=user_id,
            points_enabled=points_enabled,
            signup_servers=signup_servers,
            renew_code_targets=renew_code_targets,
            extend_targets=extend_targets,
            traffic_targets=traffic_targets,
            now=resolved_now,
            renew_advance_days=renew_advance_days,
        )

    async def grant_points(
        self,
        user_id: int,
        amount: int,
        *,
        label: str = "积分奖励",
    ) -> GrantedReward | None:
        """为目标 Telegram 用户直接增加社区积分（仅在全局积分启用且分值 > 0 时生效）。"""
        if amount <= 0 or not await self.config_repo.is_points_enabled():
            return None
        user = await self.telegram_repo.get_or_create(user_id)
        user.score = int(user.score) + int(amount)
        await self.session.commit()
        await self.session.refresh(user)
        return GrantedReward(
            granted=True,
            category=LuckyRewardCategory.POINTS,
            label=label,
            points_delta=int(amount),
            summary_text=f"{int(amount)} 积分",
        )

    async def grant_code(
        self,
        eligibility: UserRewardEligibility,
        *,
        code_type: Literal["signup", "renew"],
        label: str = "",
        choice_fn: Callable[[Sequence[Any]], Any] = choice,
    ) -> GrantedReward | None:
        """按资格快照发放注册码或续期码；无可用目标服务器时返回 ``None``。

        返回的 ``summary_text`` 仅包含脱敏文案（不含明文激活码），明文由 ``code_value`` 单独携带，
        由调用方遵守 ADR-0005 仅经私聊交付。
        """
        if code_type == "signup":
            if not eligibility.signup_servers:
                return None
            target_server = choice_fn(eligibility.signup_servers)
            code_name = "注册码"
            resolved_label = label or "注册码奖励"
        else:
            if not eligibility.renew_code_targets:
                return None
            bucket = select_priority_bucket(
                eligibility.renew_code_targets,
                lambda item: expiry_target_tier(
                    item[2],
                    item[3],
                    now=eligibility.now,
                    advance_days=eligibility.renew_advance_days,
                ),
            )
            chosen_sid = choice_fn(bucket)[1]
            target_server = await self.server_repo.get_by_id(chosen_sid, fresh=True)
            if target_server is None or not target_server.is_enabled:
                return None
            code_name = "续期码"
            resolved_label = label or "续期码奖励"

        if target_server.id is None:
            return None

        server_name = str(target_server.name)
        code = await self.code_repo.create(
            code_type, target_server.code_expiry_days, target_server.id
        )
        return GrantedReward(
            granted=True,
            category=LuckyRewardCategory.CODE,
            label=resolved_label,
            code_id=int(code.id),
            code_value=str(code.code),
            code_type=code_type,
            code_expires_at=code.expires_at,
            server_id=int(target_server.id),
            server_name=server_name,
            summary_text=f"{server_name} {code_name} 1 枚",
        )

    async def grant_extend(
        self,
        eligibility: UserRewardEligibility,
        *,
        extend_days: int,
        label: str = "",
        log_context: str = "社区奖励恢复媒体账号",
        choice_fn: Callable[[Sequence[Any]], Any] = choice,
    ) -> GrantedReward | None:
        """按优先级梯队选取 1 个媒体账号直接延长有效期，遵守 ADR-0002 并在上游失败时发运维告警。

        Args:
            eligibility: 目标 Telegram 用户的奖励资格快照（含候选延寿账号列表）。
            extend_days: 本次延长的有效天数（<= 0 时直接返回 ``None``）。
            label: 奖励展示标签，留空时默认生成 ``"{extend_days}天延寿"``。
            log_context: 写入日志与运维告警的操作上下文描述。
            choice_fn: 同梯队候选随机选择函数（支持测试注入）。

        Returns:
            成功发放时返回 ``GrantedReward``；无可用账号或上游均失败时返回 ``None``。

        副作用：获取账号级并发锁、按需调用外部媒体服务器解封账号、更新数据库有效期、
        重排账号生命周期定时任务，以及在上游解封失败时发射运维告警。
        """
        if extend_days <= 0:
            return None
        remaining = list(eligibility.extend_targets)
        while remaining:
            bucket = select_priority_bucket(
                remaining,
                lambda item: expiry_target_tier(
                    item[2],
                    item[3],
                    now=eligibility.now,
                    advance_days=eligibility.renew_advance_days,
                ),
            )
            picked = choice_fn(bucket)
            remaining.remove(picked)
            uid, sid, _, _, _ = picked

            async with get_account_lock(uid, sid):
                await self.media_repo.end_clean_read_tx()
                fresh_mu = await self.media_repo.get_by_id(uid, sid, fresh=True)
                fresh_srv = await self.server_repo.get_by_id(sid, fresh=True)
                if fresh_mu is None or fresh_srv is None or not fresh_srv.is_enabled:
                    continue

                server_name = str(fresh_srv.name)
                media_id = str(fresh_mu.media_id)
                media_name = str(fresh_mu.media_name)
                # 仅当清除过期封禁且账号不同时处于超流停用时才解封外部账户（ADR-0002）
                keep_disabled = compute_external_disabled_state(
                    is_banned=False,
                    is_traffic_suspended=bool(fresh_mu.is_traffic_suspended),
                )
                if (
                    fresh_mu.is_banned or fresh_mu.delete_at is not None
                ) and not keep_disabled:
                    outcome = await sync_external_disabled_state(
                        self.media_clients.get(sid),
                        media_id=media_id,
                        target_disabled=False,
                        log_context=log_context,
                        user_id=uid,
                        server_id=sid,
                    )
                    if not outcome.ok:
                        await self._emit_upstream_ops_alert(
                            server=fresh_srv,
                            operation=log_context,
                            error_message=(
                                str(outcome.error)
                                if outcome.error is not None
                                else "外部媒体账号解封失败"
                            ),
                            source_key=f"reward_extend_unban:{sid}",
                        )
                        continue

                updated_mu = await self.media_repo.extend_expiry(fresh_mu, extend_days)
                schedule_account_lifecycle_jobs(
                    getattr(getattr(self.app, "state", None), "scheduler", None),
                    updated_mu,
                )
                new_expires_at = updated_mu.expires_at
                still_traffic_suspended = bool(updated_mu.is_traffic_suspended)

            exp_str = format_local(new_expires_at, "%Y-%m-%d %H:%M")
            return GrantedReward(
                granted=True,
                category=LuckyRewardCategory.EXTEND,
                label=label or f"{extend_days}天延寿",
                server_id=sid,
                server_name=server_name,
                media_id=media_id,
                media_name=media_name,
                extend_days=extend_days,
                new_expires_at=new_expires_at,
                still_traffic_suspended=still_traffic_suspended,
                summary_text=f"{server_name}({media_name}) 账号延寿 {extend_days} 天（至 {exp_str}）",
            )
        return None

    async def grant_traffic_pack(
        self,
        eligibility: UserRewardEligibility,
        *,
        traffic_pack_ratio: float,
        label: str = "",
        log_context: str = "社区奖励流量包解除超流停用",
        choice_fn: Callable[[Sequence[Any]], Any] = choice,
    ) -> GrantedReward | None:
        """按优先级梯队选取 1 个有限流媒体账号发放当期流量包并按 ADR-0002 安全解封。

        Args:
            eligibility: 目标 Telegram 用户的奖励资格快照（含候选限流账号列表）。
            traffic_pack_ratio: 相对服务器单份流量包规格的发放倍率（<= 0 时返回 ``None``）。
            label: 奖励展示标签，留空时默认生成 ``"当期流量包"``。
            log_context: 写入日志与运维告警的操作上下文描述。
            choice_fn: 同梯队候选随机选择函数（支持测试注入）。

        Returns:
            成功发放时返回 ``GrantedReward``（含增补字节数、解封及重试状态）；无可用账号时返回 ``None``。

        副作用：获取账号级并发锁、累加 ``traffic_pack_bytes`` 并提交数据库事务、
        同步流量告警标记；若账号原处于超流停用且恢复正余量，则尝试解封媒体账号并在失败时调度后台重试与发射运维告警。
        """
        if traffic_pack_ratio <= 0:
            return None
        remaining = list(eligibility.traffic_targets)
        scheduler = getattr(getattr(self.app, "state", None), "scheduler", None)
        while remaining:
            bucket = select_priority_bucket(
                remaining,
                lambda item: traffic_target_tier(item[2], item[3]),
            )
            picked = choice_fn(bucket)
            remaining.remove(picked)
            uid, sid, _, _, _ = picked

            async with get_account_lock(uid, sid):
                await self.media_repo.end_clean_read_tx()
                fresh_mu = await self.media_repo.get_by_id(uid, sid, fresh=True)
                fresh_srv = await self.server_repo.get_by_id(sid, fresh=True)
                global_traffic_on = await self.config_repo.is_traffic_enabled()
                if fresh_mu is None or not is_traffic_quota_limited(
                    global_traffic_on, fresh_srv
                ):
                    continue
                assert fresh_srv is not None

                unit_bytes = calculate_traffic_pack_unit_bytes(fresh_srv)
                added_bytes = max(1, round(unit_bytes * traffic_pack_ratio))
                fresh_mu.traffic_pack_bytes = (
                    max(0, int(fresh_mu.traffic_pack_bytes or 0)) + added_bytes
                )
                bal = calculate_traffic_balances(
                    fresh_srv.traffic_quota_bytes,
                    fresh_mu.cycle_traffic_adjustment_bytes,
                    fresh_mu.cycle_traffic_bytes,
                    fresh_mu.traffic_pack_bytes,
                )
                sync_traffic_alert_flags(fresh_mu, bal)

                was_suspended = bool(fresh_mu.is_traffic_suspended)
                still_banned = bool(fresh_mu.is_banned)
                unsuspended = False
                retry_scheduled = False
                upstream_error = False
                if was_suspended and (bal.total_remaining_bytes or 0) > 0:
                    target_disabled = compute_external_disabled_state(
                        is_banned=still_banned,
                        is_traffic_suspended=False,
                    )
                    if not target_disabled:
                        outcome = await sync_external_disabled_state(
                            self.media_clients.get(sid),
                            media_id=fresh_mu.media_id,
                            target_disabled=False,
                            treat_404_as_synced=True,
                            log_context=log_context,
                            user_id=uid,
                            server_id=sid,
                        )
                        if outcome.ok:
                            fresh_mu.is_traffic_suspended = False
                            clear_traffic_unsuspend_job(scheduler, uid, sid)
                            unsuspended = True
                        else:
                            upstream_error = True
                            retry_scheduled = True
                            schedule_traffic_unsuspend_retry(
                                scheduler,
                                uid,
                                sid,
                                run_date=utc_now() + timedelta(minutes=15),
                            )
                            await self._emit_upstream_ops_alert(
                                server=fresh_srv,
                                operation=log_context,
                                error_message=(
                                    str(outcome.error)
                                    if outcome.error is not None
                                    else "流量包解封外部媒体账号失败"
                                ),
                                source_key=f"reward_traffic_unsuspend:{sid}",
                            )
                    else:
                        # 账号同时处于过期封禁时仅清除超流标记，严禁外部解封（ADR-0002）
                        fresh_mu.is_traffic_suspended = False
                        clear_traffic_unsuspend_job(scheduler, uid, sid)

                try:
                    await self.media_repo.session.commit()
                    await self.media_repo.session.refresh(fresh_mu)
                except SQLAlchemyError as exc:
                    logger.warning(
                        "社区奖励发放当期流量包提交失败，尝试回退其他候选: user_id={}, server_id={}, err={}",
                        uid,
                        sid,
                        exc,
                    )
                    await self.media_repo.session.rollback()
                    continue

                server_name = str(fresh_srv.name)
                media_id = str(fresh_mu.media_id)
                media_name = str(fresh_mu.media_name)
                pack_total_bytes = int(fresh_mu.traffic_pack_bytes)
                next_reset_at = fresh_mu.next_reset_at

            added_str = format_traffic_bytes(added_bytes)
            return GrantedReward(
                granted=True,
                category=LuckyRewardCategory.TRAFFIC,
                label=label or "当期流量包",
                server_id=sid,
                server_name=server_name,
                media_id=media_id,
                media_name=media_name,
                traffic_added_bytes=added_bytes,
                traffic_pack_total_bytes=pack_total_bytes,
                next_reset_at=next_reset_at,
                unsuspended=unsuspended,
                still_banned=still_banned,
                retry_scheduled=retry_scheduled,
                upstream_error=upstream_error,
                summary_text=f"{server_name}({media_name}) 当期流量包 {added_str}",
            )
        return None

    async def grant_random_from_options(
        self,
        user_id: int,
        options: Sequence[RewardOption],
        *,
        eligibility: UserRewardEligibility | None = None,
        now: datetime | None = None,
        choices_fn: Callable[[Sequence[Any], Sequence[int]], list[Any]] = choices,
        choice_fn: Callable[[Sequence[Any]], Any] = choice,
        randint_fn: Callable[[int, int], int] = randint,
        log_context_prefix: str = "限时小游戏",
    ) -> GrantedReward:
        """按动态资格过滤候选奖励并按权重随机发放；若单类发放因竞态或上游异常失败则自动回退其余候选。

        Args:
            user_id: 获奖 Telegram 用户 ID。
            options: 本档位可选的四类资产奖励定义列表。
            eligibility: 可选预采集的用户资格快照；缺省时即时采集。
            now: 可选注入时间。
            choices_fn: 加权抽取函数（支持测试注入确定性随机源）。
            choice_fn: 等权抽取函数（支持测试注入）。
            randint_fn: 整数区间随机函数（支持测试注入）。
            log_context_prefix: 日志与运维告警上下文前缀。

        Returns:
            ``GrantedReward``；若候选池为空则 ``empty_pool=True, granted=False`` 且无任何写库副作用。
        """
        resolved_elig = eligibility or await self.collect_eligibility(user_id, now=now)
        remaining = resolved_elig.filter_options(options)
        if not remaining:
            return GrantedReward(granted=False, empty_pool=True)

        saw_upstream_failure = False
        while remaining:
            picked: RewardOption = choices_fn(
                remaining, [opt.weight for opt in remaining]
            )[0]
            remaining = [opt for opt in remaining if opt is not picked]

            result: GrantedReward | None = None
            if picked.category == LuckyRewardCategory.POINTS:
                low = max(1, int(picked.points_min))
                high = max(low, int(picked.points_max))
                pts = randint_fn(low, high)
                result = await self.grant_points(user_id, pts, label=picked.label)
            elif picked.category == LuckyRewardCategory.CODE and picked.code_type:
                result = await self.grant_code(
                    resolved_elig,
                    code_type=picked.code_type,
                    label=picked.label,
                    choice_fn=choice_fn,
                )
            elif picked.category == LuckyRewardCategory.EXTEND:
                result = await self.grant_extend(
                    resolved_elig,
                    extend_days=picked.extend_days,
                    label=picked.label,
                    log_context=f"{log_context_prefix}延寿恢复媒体账号",
                    choice_fn=choice_fn,
                )
                if result is None:
                    saw_upstream_failure = True
            elif picked.category == LuckyRewardCategory.TRAFFIC:
                result = await self.grant_traffic_pack(
                    resolved_elig,
                    traffic_pack_ratio=picked.traffic_pack_ratio,
                    label=picked.label,
                    log_context=f"{log_context_prefix}流量包解除超流停用",
                    choice_fn=choice_fn,
                )
                if result is None:
                    saw_upstream_failure = True

            if result is not None and result.granted:
                return result

        return GrantedReward(
            granted=False,
            empty_pool=False,
            upstream_error=saw_upstream_failure,
        )

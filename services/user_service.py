import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from random import choice, choices, randint
from typing import Any, Literal

from fastapi import FastAPI
from httpx2 import HTTPError
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from clients.media_service import MediaService
from core.billing_anchor import backfill_billing_cycle
from core.config import get_settings
from core.economy_policy import (
    DEFAULT_TRAFFIC_PACK_COST_SCORE,
    DEFAULT_TRAFFIC_PACK_SIZE_GIB,
    DEFAULT_TRAFFIC_PACK_UNIT_BYTES,
    LUCKY_REWARD_SPEC_MAP,
    LuckyRewardCategory,
    LuckyRewardKind,
    LuckyRewardSpec,
    RenameQuote,
    TrafficBalance,
    build_eligible_lucky_rewards,
    calculate_lucky_points_reward,
    calculate_request_points_cost,
    calculate_traffic_balances,
    calculate_traffic_pack_points_cost,
    calculate_traffic_pack_unit_bytes,
    evaluate_request_access,
    evaluate_traffic_pack_access,
    is_auto_renew_open,
    is_traffic_effective,
    is_watch_time_effective,
    quote_rename,
)
from core.media_utils import get_account_lock
from core.telegram_message import TelegramMessage
from core.time_utils import (
    format_local,
    local_day_start_utc,
    local_today,
    to_local,
    utc_now,
)
from models.nginx import format_traffic_bytes
from models.orm import (
    MEDIA_SERVER_TYPES,
    RegistrationMode,
    ScoreReason,
    ServerInstance,
    TelegramUser,
)
from repositories.code_repo import CodeRepository
from repositories.config_repo import ConfigRepository
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.external_accounts import delete_external_account
from services.job_schedule import (
    remove_account_lifecycle_jobs,
)
from services.notification_renderer import (
    AdminUserActionPayload,
    EffectiveEconomyContext,
)
from services.notification_service import (
    emit_notification_safely,
    resolve_tg_display_name,
)
from services.request_service import RequestService
from services.result import Result
from services.reward_service import CommunityRewardService, UserRewardEligibility
from services.watch_time.renewal import evaluate_watch_time_renewal

settings = get_settings()


@dataclass(slots=True)
class _LuckyCheckinContext:
    """单次幸运签到上下文快照（组合通用四类资产资格快照与签到连签信息）"""

    user_id: int
    username: str | Literal[False] | None
    is_consecutive: bool
    points_cfg: dict[str, Any]
    eligibility: UserRewardEligibility

    @property
    def signup_servers(self) -> list[int]:
        """兼容代理：可发放注册码的目标服务器列表。"""
        return self.eligibility.signup_servers

    @property
    def renew_code_targets(self) -> list[tuple[int, int, datetime, bool, str]]:
        """兼容代理：可发放续期码的候选账号列表。"""
        return self.eligibility.renew_code_targets

    @property
    def extend_targets(self) -> list[tuple[int, int, datetime, bool, str]]:
        """兼容代理：可直接延寿的候选账号列表。"""
        return self.eligibility.extend_targets

    @property
    def traffic_targets(self) -> list[tuple[int, int, bool, TrafficBalance, str]]:
        """兼容代理：可发放当期流量包的候选账号列表。"""
        return self.eligibility.traffic_targets

    @property
    def now(self) -> datetime:
        """兼容代理：快照采集时间。"""
        return self.eligibility.now

    @property
    def renew_advance_days(self) -> int:
        """兼容代理：提前续期窗口天数。"""
        return self.eligibility.renew_advance_days


class UserService:
    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        """初始化用户服务及关联的数据仓储、媒体服务器客户端映射。

        Args:
            app: FastAPI 应用实例，用于读取运行期媒体客户端与调度器引用。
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
        self.reward_service = CommunityRewardService(app, session)

    async def perform_checkin(
        self, user_id: int, username: str | Literal[False] | None
    ) -> Result:
        """执行用户签到逻辑，并在入口统一校验积分总开关与签到子开关。

        Args:
            user_id: Telegram 用户 ID。
            username: Telegram 显示名称或用户名。

        Returns:
            包含成功标志与提示消息的 Result 对象。
        """
        # 防止直调服务绕过 Bot 指令守卫触发常规或幸运签到奖励
        allowed, reason = await self.config_repo.check_points_feature(
            ConfigRepository.KEY_ENABLE_POINTS_CHECKIN
        )
        if not allowed:
            return Result(success=False, message=reason)

        user = await self.telegram_repo.get_or_create(user_id)

        today = local_today()
        last_date = to_local(user.last_checkin).date()

        if user.last_checkin:
            if last_date == today:
                return self._already_checked_in(user_id)

            is_consecutive = last_date == (today - timedelta(days=1))
        else:
            is_consecutive = False
        points_cfg = await self.config_repo.get_points_config()
        bonus = (
            int(points_cfg["points_checkin_consecutive_bonus"]) if is_consecutive else 0
        )

        consecutive_checkin_count = (
            (user.consecutive_checkin_count + 1) if is_consecutive else 1
        )
        lucky_interval = int(points_cfg["points_checkin_lucky_interval"])
        is_lucky = (
            lucky_interval > 0 and consecutive_checkin_count % lucky_interval == 0
        )

        # 先占用当日资格再发奖：发奖含外部调用，若事后才记录签到，连续发送的签到会各得一份奖励
        if not await self.telegram_repo.claim_checkin(
            user_id,
            day_start=local_day_start_utc(),
            is_consecutive=is_consecutive,
        ):
            return self._already_checked_in(user_id)

        if not is_lucky:
            checkin_min = int(points_cfg["points_checkin_min"])
            checkin_max = max(checkin_min, int(points_cfg["points_checkin_max"]))
            base_score = randint(checkin_min, checkin_max)
            final_score = base_score + bonus

            user = await self.telegram_repo.update_score(
                user_id, final_score, reason=ScoreReason.CHECKIN
            )
            outcome = "获得了" if final_score >= 0 else "手气不佳，抽到"
            msg = TelegramMessage.render_markdown(
                t"✅ 签到成功！[{username}](tg://user?id={user_id}){outcome} **{final_score}** 积分。"
            )
            if is_consecutive:
                msg += f"\n(基础 {base_score} + 连签 {bonus})"
            if final_score < 0 and user.score == 0:
                msg += "\n(积分已为 0，不会扣成负数)"
            return Result(success=True, message=msg)
        return await self._perform_lucky_checkin(
            user, username, is_consecutive, points_cfg=points_cfg
        )

    @staticmethod
    def _already_checked_in(user_id: int) -> Result:
        return Result(
            success=False,
            message=f"[您](tg://user?id={user_id})今天已经签到过了，请明天再来！",
        )

    async def _collect_lucky_checkin_context(
        self,
        *,
        user_id: int,
        username: str | Literal[False] | None,
        is_consecutive: bool,
        target_pairs: list[tuple[int, int]],
        points_cfg: dict[str, Any],
    ) -> _LuckyCheckinContext:
        """收集幸运签到抽奖所需的服务器能力状态与用户各账号资格快照（委托通用发奖服务）。

        Args:
            user_id: Telegram 用户 ID。
            username: 用于展示的用户名或显示名。
            is_consecutive: 本次是否处于连续签到周期。
            target_pairs: 提前提取的用户媒体账号主键对列表 ``[(user_id, server_id), ...]``。
            points_cfg: 积分与签到规则配置字典。

        Returns:
            过滤与刷新后供奖池构建及奖励发放使用的 ``_LuckyCheckinContext``。
        """
        eligibility = await self.reward_service.collect_eligibility(
            user_id=user_id,
            target_pairs=target_pairs,
        )
        return _LuckyCheckinContext(
            user_id=user_id,
            username=username,
            is_consecutive=is_consecutive,
            points_cfg=points_cfg,
            eligibility=eligibility,
        )

    async def _grant_lucky_points_reward(
        self, ctx: _LuckyCheckinContext, spec: LuckyRewardSpec
    ) -> Result:
        """发放幸运签到多档位积分奖励（读取配置的签到区间与连签奖励）。"""
        breakdown = calculate_lucky_points_reward(
            spec,
            checkin_min=int(ctx.points_cfg["points_checkin_min"]),
            checkin_max=int(ctx.points_cfg["points_checkin_max"]),
            consecutive_bonus=int(ctx.points_cfg["points_checkin_consecutive_bonus"]),
            is_consecutive=ctx.is_consecutive,
            randint_fn=randint,
        )
        await self.telegram_repo.update_score(
            ctx.user_id, breakdown.total, reason=ScoreReason.LUCKY_CHECKIN
        )
        header_map = {
            LuckyRewardKind.POINTS_DOUBLE: "🎉 **幸运签到·积分翻倍！**",
            LuckyRewardKind.POINTS_TRIPLE: "🔥 **幸运签到·三倍暴击！**",
            LuckyRewardKind.POINTS_JACKPOT: "👑 **幸运签到·超级积分福袋！**",
        }
        header = header_map.get(spec.kind, "🎉 **幸运签到！**")
        uid = ctx.user_id
        uname = ctx.username
        msg = TelegramMessage.render_markdown(
            t"{header:raw} [{uname}](tg://user?id={uid})获得了 **{breakdown.total}** 积分。"
        )
        detail = (
            f"奖池 {breakdown.base_total}"
            if spec.kind == LuckyRewardKind.POINTS_JACKPOT
            else f"基础 {breakdown.base_roll} × {breakdown.multiplier}"
        )
        if ctx.is_consecutive and breakdown.bonus > 0:
            detail += f" + 连签 {breakdown.bonus}"
        msg += f"\n({detail})"
        return Result(success=True, message=msg)

    async def _grant_lucky_code_reward(
        self, ctx: _LuckyCheckinContext, spec: LuckyRewardSpec
    ) -> Result | None:
        """发放独立区分的注册码或续期码奖励（委托通用发奖服务）；无可用目标服务器时返回 ``None``。"""
        code_type: Literal["signup", "renew"] = (
            "signup" if spec.code_type == "signup" else "renew"
        )
        title = "注册码大奖" if code_type == "signup" else "续期码大奖"
        code_name = "注册码" if code_type == "signup" else "续期码"
        granted = await self.reward_service.grant_code(
            ctx.eligibility,
            code_type=code_type,
            label=title,
            choice_fn=choice,
        )
        if granted is None or not granted.code_value or granted.code_expires_at is None:
            return None

        uid = ctx.user_id
        uname = ctx.username
        server_name = granted.server_name
        code_value = granted.code_value
        exp_str = format_local(granted.code_expires_at, "%Y-%m-%d")
        return Result(
            success=True,
            message=TelegramMessage.render_markdown(
                t"🎉 **幸运签到·{title}！** [{uname}](tg://user?id={uid})抽中 **{server_name}** 的 **{code_name}**，已通过私信发送给您。"
            ),
            private_message=TelegramMessage.render_markdown(t"""\
                🎁 幸运签到·{code_name}奖励！
                服务器: {server_name}
                类型: {code_name}
                代码: `{code_value}`
                有效期至: {exp_str}
                请妥善保管！"""),
        )

    async def _grant_lucky_extend_reward(
        self, ctx: _LuckyCheckinContext, spec: LuckyRewardSpec
    ) -> Result | None:
        """随机选取 1 个媒体账号直接延长有效期（委托通用发奖服务，遵守 ADR-0002）。"""
        granted = await self.reward_service.grant_extend(
            ctx.eligibility,
            extend_days=spec.extend_days,
            label=spec.label,
            log_context="签到续期恢复媒体账号",
            choice_fn=choice,
        )
        if granted is None or granted.new_expires_at is None:
            return None

        uid = ctx.user_id
        uname = ctx.username
        server_name = granted.server_name
        exp_str = format_local(granted.new_expires_at, "%Y-%m-%d %H:%M")
        msg = TelegramMessage.render_markdown(
            t"🎉 **幸运签到·{spec.label}！** [{uname}](tg://user?id={uid})的媒体账号 ({server_name}) 已自动延长 **{spec.extend_days}** 天有效期至 `{exp_str}`！"
        )
        if granted.still_traffic_suspended:
            msg += (
                "\n（提示：该账号当前仍处于超流停用状态，恢复流量额度后即可正常播放）"
            )
        return Result(success=True, message=msg)

    async def _grant_lucky_traffic_reward(
        self, ctx: _LuckyCheckinContext, spec: LuckyRewardSpec
    ) -> Result | None:
        """随机选取 1 个有限流媒体账号发放当期流量包并安全解封（委托通用发奖服务）。"""
        granted = await self.reward_service.grant_traffic_pack(
            ctx.eligibility,
            traffic_pack_ratio=spec.traffic_pack_ratio,
            label=spec.label,
            log_context="幸运签到流量包解除超流停用",
            choice_fn=choice,
        )
        if granted is None:
            return None

        scheduler = getattr(getattr(self.app, "state", None), "scheduler", None)
        uid = ctx.user_id
        uname = ctx.username
        server_name = granted.server_name
        added_str = format_traffic_bytes(granted.traffic_added_bytes)
        pack_total_str = format_traffic_bytes(granted.traffic_pack_total_bytes)
        reset_clause = (
            f"将于 {format_local(granted.next_reset_at, '%Y-%m-%d %H:%M')} 账期重置时清零"
            if granted.next_reset_at is not None
            else "将于本周期重置时清零"
        )
        msg = TelegramMessage.render_markdown(
            t"🎉 **幸运签到·{spec.label}！** [{uname}](tg://user?id={uid})的媒体账号 ({server_name}) 获得 **{added_str}** 当期流量包（当前流量包余额 {pack_total_str}，{reset_clause}）！"
        )
        if granted.unsuspended:
            msg += "\n✅ 已为您自动解除超流停用，播放权限已恢复！"
        elif granted.still_banned:
            msg += "\n（提示：该账号仍处于过期封禁状态，续期后即可恢复播放）"
        elif granted.retry_scheduled:
            msg += (
                "\n（提示：外部解封暂时失败，已登记自动重试任务）"
                if scheduler is not None
                else "\n（提示：外部解封暂时失败，请稍后重试或联系管理员处理）"
            )
        return Result(success=True, message=msg)

    async def _perform_lucky_checkin(
        self,
        user: TelegramUser,
        username: str | Literal[False] | None,
        is_consecutive: bool,
        *,
        points_cfg: dict[str, Any] | None = None,
    ) -> Result:
        """执行幸运签到动态抽奖，区分并按资格过滤多档积分、注册/续期码、账号延寿与当期流量包。

        基于全局开关、服务器生效态与用户当前账号绑定情况动态构建奖池；
        多服场景下按优先级梯队随机选取 1 个目标媒体账号发放延寿或当期流量包，
        并严格遵守 ADR-0002（超流停用与过期封禁隔离）及 ADR-0004（流量包当期清零）。

        Args:
            user: 当前签到的 Telegram 用户 ORM 对象。
            username: 用于展示的用户名或显示名；无用户名时为 ``None``/``False``。
            is_consecutive: 本次签到是否计入连续签到周期。
            points_cfg: 可选的已加载积分配置字典；缺省时自动从仓储读取。

        Returns:
            包含签到群消息文案及可选激活码私聊文案的 ``Result`` 对象。
        """
        # 提前提取纯标量 ID 与关联账号主键，避免后续刷新/提交事务导致 ORM 属性过期
        user_id = int(user.id)
        target_pairs = [
            (int(mu.id), int(mu.server_id)) for mu in (user.media_users or [])
        ]
        resolved_cfg = points_cfg or await self.config_repo.get_points_config()
        ctx = await self._collect_lucky_checkin_context(
            user_id=user_id,
            username=username,
            is_consecutive=is_consecutive,
            target_pairs=target_pairs,
            points_cfg=resolved_cfg,
        )
        eligible_specs = build_eligible_lucky_rewards(
            has_signup_servers=bool(ctx.signup_servers),
            has_renew_code_servers=bool(ctx.renew_code_targets),
            has_extend_accounts=bool(ctx.extend_targets),
            has_traffic_accounts=bool(ctx.traffic_targets),
        )
        candidate_kinds = [spec.kind for spec in eligible_specs]
        candidate_weights = [spec.weight for spec in eligible_specs]
        raw_choice = choices(candidate_kinds, candidate_weights)[0]
        try:
            chosen_kind = LuckyRewardKind(raw_choice)
        except ValueError:
            chosen_kind = LuckyRewardKind.POINTS_DOUBLE
        chosen_spec = LUCKY_REWARD_SPEC_MAP[chosen_kind]

        result: Result | None = None
        if chosen_spec.category == LuckyRewardCategory.CODE:
            result = await self._grant_lucky_code_reward(ctx, chosen_spec)
        elif chosen_spec.category == LuckyRewardCategory.EXTEND:
            result = await self._grant_lucky_extend_reward(ctx, chosen_spec)
        elif chosen_spec.category == LuckyRewardCategory.TRAFFIC:
            result = await self._grant_lucky_traffic_reward(ctx, chosen_spec)
        elif chosen_spec.category == LuckyRewardCategory.POINTS:
            result = await self._grant_lucky_points_reward(ctx, chosen_spec)

        if result is not None:
            return result
        # 并发竞态导致选中奖品已失效时，安全兜底为双倍积分
        return await self._grant_lucky_points_reward(
            ctx, LUCKY_REWARD_SPEC_MAP[LuckyRewardKind.POINTS_DOUBLE]
        )

    async def get_user_info_data(self, user_id: int) -> dict:
        """获取指定 Telegram 用户的结构化个人与媒体账号概览数据

        包括基础积分、签到统计、周期/总有效播放时长、各媒体账号的保活资格、
        本周期流量消耗、月基础流量配额、剩余基础流量及平滑推导后的下次重置时间。

        Args:
            user_id: Telegram 用户 ID。

        Returns:
            包含 Telegram 用户记录、各媒体账号明细及可注册服务器的聚合字典。
        """
        user = await self.telegram_repo.get_or_create(user_id)
        base_renew_score = int(await self.telegram_repo.get_renew_score())
        discount = await self.config_repo.get_points_discount_snapshot()
        renew_score = discount.effective_score(base_renew_score, "renew")
        register_score = discount.effective_score(base_renew_score, "register")
        generate_code_score = discount.effective_score(
            base_renew_score, "generate_code"
        )
        request_base_score = discount.effective_score(base_renew_score, "request")
        rename_base_score = discount.effective_score(base_renew_score, "rename")
        traffic_pack_base_score = discount.effective_score(
            base_renew_score, "traffic_pack"
        )
        global_watch_time_enabled = await self.config_repo.is_watch_time_enabled()
        global_traffic_enabled = await self.config_repo.is_traffic_enabled()
        global_points_enabled = (
            await self.config_repo.get_settings(
                ConfigRepository.KEY_ENABLE_POINTS, "true"
            )
            == "true"
        )
        effective_points = await self.config_repo.get_effective_points_switches()
        enable_points_register = bool(
            effective_points.get("enable_points_register", False)
        )
        enable_points_request = bool(
            effective_points.get("enable_points_request", False)
        )
        enable_points_renew = bool(effective_points.get("enable_points_renew", False))
        enable_points_generate_code = bool(
            effective_points.get("enable_points_generate_code", False)
        )
        enable_points_traffic_pack = bool(
            effective_points.get("enable_points_traffic_pack", False)
        )

        media_accounts = []
        registered_server_ids: set[int] = set()
        cycle_watch_time_seconds = 0
        total_watch_time_seconds = 0
        if user.media_users:
            for mu in user.media_users:
                server = await self.server_repo.get_by_id(mu.server_id)
                registered_server_ids.add(mu.server_id)
                cycle_watch = int(mu.cycle_watch_time_seconds or 0)
                total_watch = int(mu.total_watch_time_seconds or 0)
                cycle_watch_time_seconds += cycle_watch
                total_watch_time_seconds += total_watch
                wt_status = evaluate_watch_time_renewal(
                    server,
                    mu,
                    global_watch_time_enabled=global_watch_time_enabled,
                )

                anchor_day = mu.anchor_day
                next_reset_at = mu.next_reset_at
                # 存量历史账号缺失锚定字段时，按现有到期日平滑推算周期重置点以保证展示完整
                if anchor_day is None or next_reset_at is None:
                    derived_anchor, _, derived_reset = backfill_billing_cycle(
                        current_expires_at=mu.expires_at,
                        anchor_day=anchor_day,
                        current_cycle_started_at=mu.cycle_started_at,
                        current_next_reset_at=next_reset_at,
                    )
                    anchor_day = derived_anchor
                    next_reset_at = derived_reset

                # 仅当全局及单服对应开关均生效时才视为启用
                enable_watch_time = is_watch_time_effective(
                    global_watch_time_enabled, server
                )
                enable_traffic = is_traffic_effective(global_traffic_enabled, server)
                request_points_cost = calculate_request_points_cost(
                    server, request_base_score
                )
                base_request_points_cost = calculate_request_points_cost(
                    server, base_renew_score
                )
                rename, base_rename = (
                    quote_rename(
                        server,
                        score,
                        has_free_rename=mu.free_rename,
                        points_enabled=global_points_enabled,
                        points_rename_enabled=effective_points["enable_points_rename"],
                    )
                    if server
                    else RenameQuote(is_open=False)
                    for score in (rename_base_score, base_renew_score)
                )
                request_open, _, _ = evaluate_request_access(
                    server,
                    cost=request_points_cost,
                    points_request_allowed=enable_points_request,
                    points_request_reason="",
                )
                pack_open, _ = evaluate_traffic_pack_access(
                    server,
                    points_pack_allowed=enable_points_traffic_pack,
                    points_pack_reason="",
                    global_traffic_enabled=global_traffic_enabled,
                )
                pack_cost = (
                    calculate_traffic_pack_points_cost(server, traffic_pack_base_score)
                    if server is not None
                    else DEFAULT_TRAFFIC_PACK_COST_SCORE
                )
                base_pack_cost = (
                    calculate_traffic_pack_points_cost(server, base_renew_score)
                    if server is not None
                    else DEFAULT_TRAFFIC_PACK_COST_SCORE
                )
                pack_unit_bytes = (
                    calculate_traffic_pack_unit_bytes(server)
                    if server is not None
                    else DEFAULT_TRAFFIC_PACK_UNIT_BYTES
                )
                pack_size_gib = float(
                    server.traffic_pack_size_gib
                    if server is not None and server.traffic_pack_size_gib
                    else DEFAULT_TRAFFIC_PACK_SIZE_GIB
                )
                cycle_traffic = max(0, int(mu.cycle_traffic_bytes or 0))
                pack_bytes = max(0, int(mu.traffic_pack_bytes or 0))
                total_traffic = max(0, int(mu.total_traffic_bytes or 0))
                is_admin_bound = bool(mu.is_admin_bound)
                bal = calculate_traffic_balances(
                    server.traffic_quota_bytes if server and not is_admin_bound else 0,
                    mu.cycle_traffic_adjustment_bytes,
                    cycle_traffic,
                    pack_bytes,
                )
                quota_bytes = bal.effective_base_quota_bytes if bal.is_limited else 0
                remaining_bytes = bal.base_remaining_bytes
                total_remaining_bytes = bal.total_remaining_bytes
                is_traffic_suspended = bool(mu.is_traffic_suspended)
                restrictions = [
                    (emoji, label)
                    for active, emoji, label in (
                        (mu.is_admin_suspended, "⛔", "管理员停用"),
                        (mu.is_security_locked, "🔒", "安全锁定"),
                        (mu.is_banned, "🚫", "封禁"),
                        (is_traffic_suspended, "⛔", "超流停用"),
                    )
                    if active
                ]
                status_text = (
                    f"{restrictions[0][0]} "
                    + " · ".join(label for _, label in restrictions)
                    if restrictions
                    else "✅ 正常"
                )

                media_accounts.append(
                    {
                        "media_user": mu,
                        "server": server,
                        "server_name": (
                            server.name if server else f"Server {mu.server_id}"
                        ),
                        "server_url": (server.display_url if server else "")
                        or "Unknown",
                        "server_type": (
                            server.server_type.capitalize() if server else "Undefined"
                        ),
                        "status_text": status_text,
                        "is_banned": mu.is_banned,
                        "is_security_locked": mu.is_security_locked,
                        "is_admin_suspended": bool(mu.is_admin_suspended),
                        "is_admin_bound": is_admin_bound,
                        "media_name": mu.media_name,
                        "expires_at": mu.expires_at,
                        "allow_subtitle_upload": (
                            server.allow_subtitle_upload if server else False
                        ),
                        "allow_request": server.allow_request if server else False,
                        "request_open": request_open,
                        "request_points_mode": (
                            server.request_points_mode if server else "fixed"
                        ),
                        "request_points_cost": request_points_cost,
                        "base_request_points_cost": base_request_points_cost,
                        "rename_open": rename.is_open,
                        "rename_points_cost": rename.cost,
                        "base_rename_points_cost": base_rename.cost,
                        "free_rename": rename.uses_free_rename,
                        "tos": server.tos if server else None,
                        "enable_watch_time": enable_watch_time,
                        "cycle_watch_time_seconds": cycle_watch,
                        "total_watch_time_seconds": total_watch,
                        "anchor_day": anchor_day,
                        "next_reset_at": next_reset_at,
                        "auto_renew": bool(mu.auto_renew),
                        "auto_renew_open": not is_admin_bound
                        and is_auto_renew_open(
                            server,
                            watch_time_renewal_open=wt_status.is_open,
                            points_renew_open=enable_points_renew,
                        ),
                        "enable_watch_time_renewal": (
                            bool(server.enable_watch_time_renewal) if server else False
                        ),
                        "watch_time_renewal_threshold_seconds": wt_status.threshold_seconds,
                        "watch_time_renewal_open": wt_status.is_open,
                        "watch_time_renewal_eligible": wt_status.is_eligible,
                        "watch_time_renewal_status_text": wt_status.status_text,
                        "watch_time_progress_percent": wt_status.progress_percent,
                        "enable_traffic": enable_traffic,
                        "traffic_limited": bal.is_limited,
                        "cycle_traffic_bytes": cycle_traffic,
                        "traffic_pack_bytes": pack_bytes,
                        "total_traffic_bytes": total_traffic,
                        "traffic_quota_bytes": quota_bytes,
                        "server_traffic_quota_bytes": bal.server_quota_bytes,
                        "cycle_traffic_adjustment_bytes": bal.adjustment_bytes,
                        "traffic_remaining_bytes": remaining_bytes,
                        "traffic_total_remaining_bytes": total_remaining_bytes,
                        "is_traffic_suspended": is_traffic_suspended,
                        "enable_traffic_auto_suspend": (
                            bool(server.enable_traffic_auto_suspend)
                            if server
                            else False
                        ),
                        "allow_traffic_pack": (
                            bool(server.allow_traffic_pack) if server else False
                        ),
                        "traffic_pack_open": pack_open and not is_admin_bound,
                        "traffic_pack_points_mode": (
                            server.traffic_pack_points_mode if server else "fixed"
                        ),
                        "traffic_pack_cost_score": pack_cost,
                        "base_traffic_pack_cost_score": base_pack_cost,
                        "traffic_pack_size_gib": pack_size_gib,
                        "traffic_pack_unit_bytes": pack_unit_bytes,
                        "can_points_renew": enable_points_renew and not is_admin_bound,
                        "can_generate_code": enable_points_generate_code,
                    }
                )

        all_enabled = await self.server_repo.get_all_enabled()
        available_servers = []
        for srv in all_enabled:
            if srv.server_type not in MEDIA_SERVER_TYPES:
                continue
            if srv.id in registered_server_ids:
                continue

            mode = srv.registration_mode
            can_register = False
            reason = ""
            status_label = ""

            if mode == RegistrationMode.CLOSE:
                reason = "该服务器未开放注册"
                status_label = "已关闭"
            elif mode == RegistrationMode.OPEN:
                can_register = True
                status_label = "开放注册"
            elif mode == RegistrationMode.COUNT:
                if srv.registration_count_limit > 0:
                    can_register = True
                    status_label = f"剩{srv.registration_count_limit}名额"
                else:
                    reason = "注册名额已满"
                    status_label = "名额已满"
            elif mode == RegistrationMode.TIME:
                with contextlib.suppress(ValueError, TypeError):
                    ts = float(srv.registration_time_limit)
                    if utc_now().timestamp() < ts:
                        can_register = True
                        status_label = "限时开放"
                    else:
                        reason = "开放注册时间已截止"
                        status_label = "已截止"
            elif mode == RegistrationMode.EXTERNAL:
                can_register = True
                status_label = "验证注册"
            elif mode == RegistrationMode.DEFAULT:
                if not enable_points_register:
                    reason = "当前仅开放激活码注册，请使用注册激活码或联系管理员。"
                    status_label = "需激活码"
                elif user.score >= register_score:
                    can_register = True
                    status_label = f"需{register_score}积分"
                else:
                    reason = (
                        f"积分不足，注册需要 {register_score} 积分（当前 {user.score}）"
                    )
                    status_label = f"需{register_score}积分"
            else:
                reason = "未知的注册模式"
                status_label = "不可用"

            requires_points = (
                mode == RegistrationMode.DEFAULT and enable_points_register
            )
            available_servers.append(
                {
                    "server_id": srv.id,
                    "server_name": srv.name,
                    "server_type": (
                        srv.server_type.capitalize() if srv.server_type else "Unknown"
                    ),
                    "server_url": srv.display_url,
                    "registration_mode": mode,
                    "can_register": can_register,
                    "reason": reason,
                    "status_label": status_label,
                    "tos": srv.tos,
                    "has_external_verification": mode == RegistrationMode.EXTERNAL,
                    "requires_points": requires_points,
                    "points_cost": register_score if requires_points else 0,
                    "base_points_cost": base_renew_score if requires_points else 0,
                }
            )

        return {
            "user": user,
            "media_accounts": media_accounts,
            "available_servers": available_servers,
            "cycle_watch_time_seconds": cycle_watch_time_seconds,
            "total_watch_time_seconds": total_watch_time_seconds,
            "enable_points": global_points_enabled,
            **effective_points,
            "enable_watch_time": global_watch_time_enabled,
            "enable_traffic": global_traffic_enabled,
            "base_renew_score": base_renew_score,
            "renew_score": renew_score,
            "register_score": register_score,
            "generate_code_score": generate_code_score,
            "points_discount": {
                "active": discount.active,
                "scheduled": discount.scheduled,
                "rate": discount.rate,
                "label": discount.label,
                "start_at": discount.start_at.isoformat()
                if discount.start_at
                else None,
                "end_at": discount.end_at.isoformat() if discount.end_at else None,
                "apply_register": discount.apply_register,
                "apply_renew": discount.apply_renew,
                "apply_generate_code": discount.apply_generate_code,
                "apply_request": discount.apply_request,
                "apply_rename": discount.apply_rename,
                "apply_traffic_pack": discount.apply_traffic_pack,
            },
        }

    async def get_user_info(self, user_id: int) -> Result:
        """获取用于 Bot 文本降级展示的用户信息（按生效开关隐藏禁用体系字段）"""
        data = await self.get_user_info_data(user_id)
        user: TelegramUser = data["user"]
        media_accounts = data["media_accounts"]

        lines = [
            "👤 **个人信息**",
            "",
            f"**Telegram ID**: `{user.id}`",
        ]
        if data["enable_points"]:
            lines.append(f"**积分**: `{user.score}`")
        if data.get("enable_points_checkin"):
            lines.append(f"**连续签到**: `{user.current_consecutive_checkin_count}` 天")
            lines.append(f"**累计签到**: `{user.checkin_count}` 天")
        lines.append(f"**警告**: `{user.warning_count}` 次")
        message = "\n".join(lines)

        if media_accounts:
            message += "\n\n**媒体账户**\n"
            for mu in media_accounts:
                parts = [
                    f"- {mu['server_name']}: {mu['media_name']} ({mu['status_text']})"
                ]
                if mu.get("enable_watch_time"):
                    cycle_min = int(mu.get("cycle_watch_time_seconds", 0)) // 60
                    total_min = int(mu.get("total_watch_time_seconds", 0)) // 60
                    parts.append(
                        f"  有效播放时长: 本周期 {cycle_min} 分钟 / 累计 {total_min} 分钟"
                    )
                if mu.get("enable_traffic"):
                    used_s = format_traffic_bytes(int(mu.get("cycle_traffic_bytes", 0)))
                    quota_val = int(mu.get("traffic_quota_bytes", 0))
                    quota_s = (
                        format_traffic_bytes(quota_val)
                        if mu.get("traffic_limited")
                        else "不限"
                    )
                    pack_val = int(mu.get("traffic_pack_bytes", 0))
                    pack_note = (
                        f"（含流量包 {format_traffic_bytes(pack_val)}）"
                        if pack_val > 0
                        else ""
                    )
                    parts.append(f"  流量用量: {used_s} / {quota_s}{pack_note}")
                message += "\n".join(parts) + "\n"

        return Result(success=True, message=message)

    async def _safe_resolve_user_name(self, user_id: int | None) -> str:
        """安全解析 Telegram 用户展示名（委托统一共享解析器）。

        Args:
            user_id: 目标 Telegram 用户 ID。

        Returns:
            非空用户名字符串；解析失败时返回空字符串。
        """

        return await resolve_tg_display_name(self.app, user_id)

    async def _emit_admin_user_action(
        self,
        payload: Any,
        *,
        skip_inbox_fallback: bool = False,
    ) -> None:
        """通过统一通知管线发送管理员操作回执与审计消息（严格隔离外部发送异常）。

        Args:
            payload: ``AdminUserActionPayload`` 载荷实例。
            skip_inbox_fallback: 目标 ``TelegramUser`` 已被删除时传 ``True``，防止站内兜底外键失效。
        """

        await emit_notification_safely(
            self.app,
            payload,
            user_id=payload.target_user_id,
            skip_inbox_fallback=skip_inbox_fallback,
            session=self.session,
        )

    async def resolve_user_display_name(
        self, user_id: int | None, *, fallback: str = ""
    ) -> str:
        """公开的 Telegram 用户展示名安全解析助手（兼容 Bot 与 Mini App 管理入口）。

        Args:
            user_id: 目标 Telegram 用户 ID（可为 ``None``）。
            fallback: 无法解析或为空时的兜底文案。

        Returns:
            解析得到的非空展示名或 ``fallback``。
        """
        resolved = await self._safe_resolve_user_name(user_id)
        return resolved if resolved else fallback

    async def snapshot_user_media_summary(
        self, user_id: int
    ) -> tuple[str | None, str | None, ServerInstance | None]:
        """在删号前采集目标用户关联媒体服务器与媒体账号摘要，供踢出审计通知使用。

        Args:
            user_id: 目标 Telegram 用户 ID。

        Returns:
            ``(server_display, media_display, single_server_or_none)`` 三元组。
        """
        user = await self.telegram_repo.get_by_id(user_id)
        if not user or not user.media_users:
            return None, None, None
        pairs: list[tuple[str, str]] = []
        last_srv: ServerInstance | None = None
        for mu in user.media_users:
            srv = await self.server_repo.get_by_id(mu.server_id)
            srv_name = srv.name if srv is not None else f"Server {mu.server_id}"
            pairs.append((srv_name, mu.media_name))
            last_srv = srv
        if len(pairs) == 1:
            return pairs[0][0], pairs[0][1], last_srv
        return ", ".join(s for s, _ in pairs), ", ".join(m for _, m in pairs), None

    async def notify_admin_ban_or_kick(
        self,
        *,
        action_type: Literal["kick", "ban"],
        target_user_id: int,
        operator_name: str = "管理员",
        target_name: str = "",
        server_name: str | None = None,
        media_name: str | None = None,
        context_server: ServerInstance | None = None,
    ) -> None:
        """发送管理员踢出或封禁操作回执与审计事件，并自动规避已删号外键兜底冲突。

        Args:
            action_type: 管理动作类型（``"kick"`` 或 ``"ban"``）。
            target_user_id: 目标 Telegram 用户 ID。
            operator_name: 执行操作的管理员展示名。
            target_name: 预解析的目标用户展示名。
            server_name: 关联服务器展示名称（可选）。
            media_name: 关联媒体账号名（可选）。
            context_server: 单服场景的服务器实例，用于构建 ADR-0004 经济上下文。
        """

        resolved_target = target_name.strip() or await self._safe_resolve_user_name(
            target_user_id
        )
        tg_exists = await self.telegram_repo.get_by_id(target_user_id) is not None
        await self._emit_admin_user_action(
            AdminUserActionPayload(
                action_type=action_type,
                target_user_id=target_user_id,
                target_user_name=resolved_target,
                operator_name=operator_name.strip() or "管理员",
                server_name=server_name,
                media_name=media_name,
                economy=EffectiveEconomyContext.from_cache(context_server),
            ),
            # 踢出删号或未入库用户不存在 TelegramUser 外键记录，跳过站内落箱防止 FK 失败
            skip_inbox_fallback=(not tg_exists),
        )

    async def kick_and_cleanup_user(
        self,
        target_user_id: int,
        *,
        client: Any,
        operator_name: str = "管理员",
        suppress_kick_error: bool = False,
    ) -> Result:
        """统一执行管理员踢出群组、删除关联账号并发送合并 kick 审计通知。

        Args:
            target_user_id: 目标 Telegram 用户 ID。
            client: Telethon 客户端包装实例，用于踢出群成员。
            operator_name: 执行操作的管理员展示名。
            suppress_kick_error: 为 ``True`` 时容忍 Telegram 踢群失败并继续清理本地记录（API 入口使用）。

        Returns:
            关联账号清理的 ``Result`` 对象，``extra_data`` 表示是否已移出群组。
        """
        target_name = await self.resolve_user_display_name(target_user_id)
        srv_name, media_name, ctx_srv = await self.snapshot_user_media_summary(
            target_user_id
        )
        is_removed = False
        with contextlib.suppress(*((Exception,) if suppress_kick_error else ())):
            await client.kick_and_ban_participant(target_user_id)
            is_removed = True

        result = await self.delete_account(
            target_user_id,
            "both",
            operator_name=operator_name,
            emit_notification=False,
        )
        # 与删号合并为单次 kick 通知，避免重复发出 delete 回执
        await self.notify_admin_ban_or_kick(
            action_type="kick",
            target_user_id=target_user_id,
            operator_name=operator_name,
            target_name=target_name,
            server_name=srv_name,
            media_name=media_name,
            context_server=ctx_srv,
        )
        result.extra_data = is_removed
        return result

    async def warn_user(
        self,
        target_user_id: int,
        *,
        increment: int = 1,
        operator_name: str = "管理员",
        reason: str = "",
    ) -> TelegramUser:
        """为目标用户累计警告次数；仅在积分惩罚通道生效时连带扣除等额积分并发送操作回执。

        Args:
            target_user_id: 目标用户 Telegram ID。
            increment: 本次新增警告次数（默认 ``1``）。
            operator_name: 执行操作的管理员显示名。
            reason: 可选操作备注说明。

        Returns:
            更新并提交后的 ``TelegramUser`` 对象。
        """

        existing = await self.telegram_repo.get_by_id(target_user_id)
        prev_score = int(existing.score) if existing is not None else 0

        warn_penalty_enabled = await self.config_repo.is_points_feature_enabled(
            ConfigRepository.KEY_ENABLE_POINTS_WARN
        )
        if warn_penalty_enabled:
            user = await self.telegram_repo.update_warn_and_score(
                target_user_id, increment=increment, detail=reason
            )
        else:
            user = await self.telegram_repo.update_warn_only(
                target_user_id, increment=increment
            )

        target_name = await self._safe_resolve_user_name(target_user_id)
        actual_delta = (int(user.score) - prev_score) if warn_penalty_enabled else None
        await self._emit_admin_user_action(
            AdminUserActionPayload(
                action_type="warn",
                target_user_id=target_user_id,
                target_user_name=target_name,
                operator_name=operator_name.strip() or "管理员",
                reason=reason,
                warning_count=int(user.warning_count),
                score_delta=actual_delta,
                current_score=int(user.score) if warn_penalty_enabled else None,
                economy=EffectiveEconomyContext.from_cache(None),
            )
        )
        return user

    async def change_user_score(
        self,
        target_user_id: int,
        score_change: int,
        *,
        operator_name: str = "管理员",
        reason: str = "",
    ) -> Result:
        """管理员手动调整用户社区积分；全局积分总开关关闭时拒绝操作，成功时发送透明回执。

        Args:
            target_user_id: 目标用户 Telegram ID。
            score_change: 积分增减量（正数加分，负数扣分）。
            operator_name: 执行操作的管理员显示名。
            reason: 可选操作备注说明。

        Returns:
            ``Result``，成功时 ``extra_data`` 携带更新后的 ``user`` 与 ``score``。
        """
        if not await self.config_repo.is_points_enabled():
            return Result(False, "全局积分总开关已关闭，无法修改积分。")
        user = await self.telegram_repo.update_score(
            target_user_id,
            score_change,
            reason=ScoreReason.ADMIN,
            detail=reason.strip() or operator_name.strip(),
        )

        target_name = await self._safe_resolve_user_name(target_user_id)
        await self._emit_admin_user_action(
            AdminUserActionPayload(
                action_type="score_adjust",
                target_user_id=target_user_id,
                target_user_name=target_name,
                operator_name=operator_name.strip() or "管理员",
                reason=reason,
                score_delta=int(score_change),
                current_score=int(user.score),
                economy=EffectiveEconomyContext.from_cache(None),
            )
        )

        prefix = "+" if score_change > 0 else ""
        return Result(
            True,
            f"已修改积分 ({prefix}{score_change})，当前积分: {user.score}",
            extra_data={"score": user.score, "user": user},
        )

    async def delete_account(
        self,
        user_id: int,
        account_type: Literal["media", "tg", "both"],
        *,
        operator_name: str = "管理员",
        emit_notification: bool = False,
        reason: str = "",
    ) -> Result:
        """删除用户关联的媒体账号或 Telegram 绑定记录，并按需发送管理员删号回执与审计。

        Args:
            user_id: 目标 Telegram 用户 ID。
            account_type: 删除范围（``media`` / ``tg`` / ``both``）。
            operator_name: 执行操作的管理员显示名。
            emit_notification: 是否发射 ``ADMIN_USER_ACTION(delete)``（如 ``/kick`` 外层统一发 ``kick`` 时传 ``False``）。
            reason: 可选操作原因说明。

        Returns:
            ``Result`` 删除结果。
        """
        # 避免循环导入

        user = await self.telegram_repo.get_by_id(user_id)
        if not user:
            return Result(True, "未找到该 Telegram 账户，无需删除。")

        target_name = await self._safe_resolve_user_name(user_id)
        deleted_media: list[tuple[str, str]] = []
        last_economy = EffectiveEconomyContext.from_cache(None)
        telegram_deleted = False

        logs = []
        has_media_failure = False
        try:
            if account_type in ["media", "both"] and user.media_users:
                for uid, sid in [(mu.id, mu.server_id) for mu in user.media_users]:
                    server = await self.server_repo.get_by_id(sid)
                    server_name = server.name if server else f"Server {sid}"
                    client = self.media_clients.get(sid)

                    async with get_account_lock(uid, sid):
                        # 以提交结束读快照：回滚会使外层仍在使用的 ORM 对象过期
                        await self.media_repo.session.commit()
                        mu = await self.media_repo.get_by_id(uid, sid, fresh=True)
                        if mu is None:
                            continue
                        if client is None and not mu.is_admin_bound:
                            has_media_failure = True
                            logs.append(
                                f"{server_name} 实例未连接，保留本地记录以便重试。"
                            )
                            continue
                        outcome = await delete_external_account(client, mu)
                        if outcome is None:
                            has_media_failure = True
                            logs.append(
                                f"删除 {server_name} 账户失败 (API错误)，保留本地记录以便重试。"
                            )
                            continue
                        logs.append(
                            {
                                "deleted": f"已删除 {server_name} 上的账户。",
                                "not_found": f"{server_name} 上的账户已不存在，已清理本地记录。",
                                "unbound": f"已解绑 {server_name} 的管理员账号，外部账号予以保留。",
                            }[outcome]
                        )
                        deleted_media.append((server_name, mu.media_name))
                        # 立即取值：后续步骤可能回滚事务，使服务器记录过期
                        last_economy = EffectiveEconomyContext.from_cache(server)
                        await self.media_repo.delete(mu)
                    remove_account_lifecycle_jobs(
                        getattr(getattr(self.app, "state", None), "scheduler", None),
                        uid,
                        sid,
                    )

            if account_type in ["tg", "both"]:
                if has_media_failure:
                    logs.append(
                        "存在未删除的媒体账户记录，已保留 Telegram 绑定记录以便重试。"
                    )
                else:
                    session = self.telegram_repo.session
                    await RequestService(self.app, session).release_requests_of(user_id)
                    await self.telegram_repo.delete_by_id(user_id)
                    telegram_deleted = True
                    logs.append("Telegram 绑定记录已清除。")

            if emit_notification and (deleted_media or telegram_deleted):
                srv_display = (
                    deleted_media[0][0]
                    if len(deleted_media) == 1
                    else (
                        ", ".join(s for s, _ in deleted_media)
                        if deleted_media
                        else None
                    )
                )
                media_display = (
                    deleted_media[0][1]
                    if len(deleted_media) == 1
                    else (
                        ", ".join(m for _, m in deleted_media)
                        if deleted_media
                        else None
                    )
                )
                await self._emit_admin_user_action(
                    AdminUserActionPayload(
                        action_type="delete",
                        target_user_id=user_id,
                        target_user_name=target_name,
                        operator_name=operator_name.strip() or "管理员",
                        server_name=srv_display,
                        media_name=media_display,
                        reason=reason,
                        economy=(
                            last_economy
                            if len(deleted_media) == 1
                            else EffectiveEconomyContext.from_cache(None)
                        ),
                    ),
                    # TelegramUser 记录已被清除时外键不可写入收件箱，跳过兜底落箱避免数据库约束冲突
                    skip_inbox_fallback=telegram_deleted,
                )

            msg = "\n".join(logs) if logs else "无关联账户需要删除。"
            return Result(not has_media_failure, msg)

        except (SQLAlchemyError, HTTPError, ValueError) as e:
            logger.exception(t"删除用户 {user_id} 账户时出错: {e}")
            return Result(False, f"删除过程中发生错误: {e!s}")

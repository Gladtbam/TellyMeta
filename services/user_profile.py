"""用户资料：积分与价格、各媒体账号的状态，以及还能注册的服务器。"""

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, get_args

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from core.billing_anchor import backfill_billing_cycle
from core.economy_policy import (
    DEFAULT_TRAFFIC_PACK_SIZE_GIB,
    PointsDiscountScope,
    PointsDiscountSnapshot,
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
from core.time_utils import utc_now
from models.nginx import format_traffic_bytes
from models.orm import (
    MEDIA_SERVER_TYPES,
    MediaUser,
    RegistrationMode,
    ServerInstance,
    TelegramUser,
)
from models.schemas import (
    AvailableServerDto,
    MediaAccountDto,
    PointsDiscountInfoDto,
    ServerBlock,
    UserInfoDto,
)
from repositories.config_repo import ConfigRepository
from repositories.lottery_repo import LotteryRepository
from repositories.notification_repo import NotificationInboxRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from repositories.verification_repo import VerificationRepository
from services.accounts.moderation import AccountModeration
from services.giveaways.blind_boxes import BlindBoxService
from services.giveaways.red_packets import RedPacketService
from services.human_check import HumanCheck
from services.leaderboard_service import LeaderboardService
from services.watch_time.renewal import evaluate_watch_time_renewal

INBOX_DAYS = 30


@dataclass(frozen=True, slots=True)
class _Economy:
    """生成一份资料时统一使用的开关与价格，避免同一页面前后不一致。

    Attributes:
        base_score: 折扣前的续期价格，按比例计价的项目都由它换算。
        discount: 当前的限时折扣。
        switches: 各项积分用途是否可用。
    """

    base_score: int
    discount: PointsDiscountSnapshot
    switches: dict[str, bool]
    points_enabled: bool
    watch_time_enabled: bool
    traffic_enabled: bool

    @classmethod
    async def load(cls, telegram_repo: TelegramRepository) -> _Economy:
        config = ConfigRepository
        return cls(
            base_score=int(await telegram_repo.get_renew_score()),
            discount=config.get_points_discount_snapshot(),
            switches=config.get_effective_points_switches(),
            points_enabled=config.is_points_enabled(),
            watch_time_enabled=config.is_watch_time_enabled(),
            traffic_enabled=config.is_traffic_enabled(),
        )

    def price(self, scope: PointsDiscountScope) -> int:
        """某一用途折扣后的基准价格。"""
        return self.discount.effective_score(self.base_score, scope)


def _describe_status(account: MediaUser) -> str:
    """列出账号当前的全部限制；以最严重的一项作为图标。"""
    restrictions = [
        (emoji, label)
        for is_active, emoji, label in (
            (account.is_admin_suspended, "⛔", "管理员停用"),
            (account.is_security_locked, "🔒", "安全锁定"),
            (account.is_banned, "🚫", "封禁"),
            (account.is_traffic_suspended, "⛔", "超流停用"),
        )
        if is_active
    ]
    if not restrictions:
        return "✅ 正常"
    return f"{restrictions[0][0]} " + " · ".join(label for _, label in restrictions)


def _describe_account(
    account: MediaUser,
    server: ServerInstance,
    economy: _Economy,
    block: ServerBlock | None,
) -> MediaAccountDto:
    """一个媒体账号的状态、用量与各项操作的价格。"""
    is_admin_bound = bool(account.is_admin_bound)
    switches = economy.switches

    anchor_day, next_reset_at = account.anchor_day, account.next_reset_at
    if anchor_day is None or next_reset_at is None:
        # 早期账号没有记录账期，按到期日推算
        anchor_day, _, next_reset_at = backfill_billing_cycle(
            current_expires_at=account.expires_at,
            anchor_day=anchor_day,
            current_cycle_started_at=account.cycle_started_at,
            current_next_reset_at=next_reset_at,
        )

    renewal = evaluate_watch_time_renewal(
        server, account, global_watch_time_enabled=economy.watch_time_enabled
    )
    traffic = calculate_traffic_balances(
        0 if is_admin_bound else server.traffic_quota_bytes,
        account.cycle_traffic_adjustment_bytes,
        max(0, account.cycle_traffic_bytes),
        max(0, account.traffic_pack_bytes),
    )
    request_cost = calculate_request_points_cost(server, economy.price("request"))
    is_request_open, _, _ = evaluate_request_access(
        server,
        cost=request_cost,
        points_request_allowed=switches["enable_points_request"],
        points_request_reason="",
    )
    is_pack_open, _ = evaluate_traffic_pack_access(
        server,
        points_pack_allowed=switches["enable_points_traffic_pack"],
        points_pack_reason="",
        global_traffic_enabled=economy.traffic_enabled,
    )
    rename, base_rename = (
        quote_rename(
            server,
            score,
            has_free_rename=account.free_rename,
            points_enabled=economy.points_enabled,
            points_rename_enabled=switches["enable_points_rename"],
        )
        for score in (economy.price("rename"), economy.base_score)
    )

    return MediaAccountDto(
        server_id=account.server_id,
        media_name=account.media_name,
        server_name=server.name,
        server_type=server.server_type.capitalize(),
        server_url=server.display_url or "Unknown",
        tos=server.tos,
        status_text=_describe_status(account),
        expires_at=account.expires_at,
        is_banned=account.is_banned,
        is_security_locked=account.is_security_locked,
        is_admin_suspended=bool(account.is_admin_suspended),
        is_admin_bound=is_admin_bound,
        server_block=block,
        anchor_day=anchor_day,
        next_reset_at=next_reset_at,
        allow_subtitle_upload=server.allow_subtitle_upload,
        # 求片
        allow_request=server.allow_request,
        request_open=is_request_open,
        request_points_mode=server.request_points_mode,
        request_points_cost=request_cost,
        base_request_points_cost=calculate_request_points_cost(
            server, economy.base_score
        ),
        # 改名
        rename_open=rename.is_open,
        rename_points_cost=rename.cost,
        base_rename_points_cost=base_rename.cost,
        free_rename=rename.uses_free_rename,
        # 续期与激活码
        can_points_renew=switches["enable_points_renew"] and not is_admin_bound,
        can_generate_code=switches["enable_points_generate_code"],
        auto_renew=bool(account.auto_renew),
        auto_renew_open=not is_admin_bound
        and is_auto_renew_open(
            server,
            watch_time_renewal_open=renewal.is_open,
            points_renew_open=switches["enable_points_renew"],
        ),
        # 观看时长
        enable_watch_time=is_watch_time_effective(economy.watch_time_enabled, server),
        cycle_watch_time_seconds=account.cycle_watch_time_seconds,
        total_watch_time_seconds=account.total_watch_time_seconds,
        enable_watch_time_renewal=bool(server.enable_watch_time_renewal),
        watch_time_renewal_threshold_seconds=renewal.threshold_seconds,
        watch_time_renewal_open=renewal.is_open,
        watch_time_renewal_eligible=renewal.is_eligible,
        watch_time_renewal_status_text=renewal.status_text,
        watch_time_progress_percent=renewal.progress_percent,
        # 流量
        enable_traffic=is_traffic_effective(economy.traffic_enabled, server),
        is_traffic_suspended=bool(account.is_traffic_suspended),
        enable_traffic_auto_suspend=bool(server.enable_traffic_auto_suspend),
        traffic_limited=traffic.is_limited,
        cycle_traffic_bytes=max(0, account.cycle_traffic_bytes),
        traffic_pack_bytes=max(0, account.traffic_pack_bytes),
        total_traffic_bytes=max(0, account.total_traffic_bytes),
        traffic_quota_bytes=(
            traffic.effective_base_quota_bytes if traffic.is_limited else 0
        ),
        server_traffic_quota_bytes=traffic.server_quota_bytes,
        cycle_traffic_adjustment_bytes=traffic.adjustment_bytes,
        traffic_remaining_bytes=traffic.base_remaining_bytes,
        traffic_total_remaining_bytes=traffic.total_remaining_bytes,
        # 流量包
        allow_traffic_pack=bool(server.allow_traffic_pack),
        traffic_pack_open=is_pack_open and not is_admin_bound,
        traffic_pack_points_mode=server.traffic_pack_points_mode,
        traffic_pack_cost_score=calculate_traffic_pack_points_cost(
            server, economy.price("traffic_pack")
        ),
        base_traffic_pack_cost_score=calculate_traffic_pack_points_cost(
            server, economy.base_score
        ),
        traffic_pack_size_gib=float(
            server.traffic_pack_size_gib or DEFAULT_TRAFFIC_PACK_SIZE_GIB
        ),
        traffic_pack_unit_bytes=calculate_traffic_pack_unit_bytes(server),
    )


def _describe_registration(
    server: ServerInstance, score: int, economy: _Economy
) -> tuple[str, str]:
    """返回注册方式的简短说明，以及现在不能注册的原因；可以注册时原因为空。"""
    match server.registration_mode:
        case RegistrationMode.CLOSE:
            return "已关闭", "该服务器未开放注册"
        case RegistrationMode.OPEN:
            return "开放注册", ""
        case RegistrationMode.EXTERNAL:
            return "验证注册", ""
        case RegistrationMode.COUNT if server.registration_count_limit > 0:
            return f"剩{server.registration_count_limit}名额", ""
        case RegistrationMode.COUNT:
            return "名额已满", "注册名额已满"
        case RegistrationMode.TIME:
            with contextlib.suppress(ValueError, TypeError):
                if utc_now().timestamp() < float(server.registration_time_limit):
                    return "限时开放", ""
            return "已截止", "开放注册时间已截止"
        case RegistrationMode.DEFAULT if not economy.switches["enable_points_register"]:
            return (
                "需激活码",
                "当前仅开放激活码注册，请使用注册激活码或联系管理员。",
            )
        case RegistrationMode.DEFAULT:
            cost = economy.price("register")
            if score >= cost:
                return f"需{cost}积分", ""
            return (
                f"需{cost}积分",
                f"积分不足，注册需要 {cost} 积分（当前 {score}）",
            )
        case _:
            return "不可用", "未知的注册模式"


def _describe_available_server(
    server: ServerInstance, score: int, economy: _Economy, *, is_group_member: bool
) -> AvailableServerDto:
    status_label, reason = _describe_registration(server, score, economy)
    requires_points = (
        server.registration_mode == RegistrationMode.DEFAULT
        and economy.switches["enable_points_register"]
    )
    human_check = HumanCheck.for_signup(server.registration_mode)
    return AvailableServerDto(
        server_id=server.id,
        server_name=server.name,
        server_type=server.server_type.capitalize(),
        # 任何人都能打开小程序，服务地址与协议只告诉群成员
        server_url=server.display_url if is_group_member else "",
        tos=server.tos if is_group_member else None,
        registration_mode=server.registration_mode,
        can_register=not reason,
        reason=reason,
        status_label=status_label,
        has_external_verification=(
            server.registration_mode == RegistrationMode.EXTERNAL
        ),
        human_check_site_key=human_check.site_key if human_check else "",
        requires_points=requires_points,
        points_cost=economy.price("register") if requires_points else 0,
        base_points_cost=economy.base_score if requires_points else 0,
    )


def _describe_discount(discount: PointsDiscountSnapshot) -> PointsDiscountInfoDto:
    return PointsDiscountInfoDto(
        active=discount.active,
        scheduled=discount.scheduled,
        rate=discount.rate,
        label=discount.label,
        start_at=discount.start_at.isoformat() if discount.start_at else None,
        end_at=discount.end_at.isoformat() if discount.end_at else None,
        **{
            f"apply_{scope}": getattr(discount, f"apply_{scope}")
            for scope in get_args(PointsDiscountScope)
        },
    )


class UserProfileService:
    """为成员首页、管理员查询与 Bot 指令生成用户资料。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.telegram_repo = TelegramRepository(session)
        self.server_repo = ServerRepository(session)

    async def get_home(self, user_id: int) -> UserInfoDto:
        """成员自己看到的首页。"""
        # 与 require_group_member 相同，未通过入群验证的不算成员
        is_member = await self._is_in_group(
            user_id
        ) and not await VerificationRepository(self.session).is_unverified_member(
            user_id
        )
        user = await self.telegram_repo.get_or_create(user_id)
        profile = await self._describe(user, is_group_member=is_member)
        unread_count, has_mandatory = await NotificationInboxRepository(
            self.session
        ).get_unread_summary(user_id, since=utc_now() - timedelta(days=INBOX_DAYS))
        profile.unread_notification_count = unread_count
        profile.has_unread_mandatory_notification = has_mandatory
        if is_member:
            await self._add_entries(profile)
        return profile

    async def get_for_admin(self, user_id: int) -> UserInfoDto:
        """管理员查询某位用户时看到的资料，会连接媒体服务器核对账号是否被停用。"""
        is_in_group = await self._is_in_group(user_id)
        user = await self.telegram_repo.get_or_create(user_id)
        blocks = await AccountModeration(self.app, self.session).find_server_blocks(
            user.media_users
        )
        profile = await self._describe(user, is_group_member=is_in_group, blocks=blocks)
        client = self.app.state.telethon_client
        with contextlib.suppress(Exception):
            username = await client.get_user_name(user_id, need_username=True)
            profile.username = str(username) if username else None
        with contextlib.suppress(Exception):
            full_name = await client.get_user_name(user_id, need_username=False)
            profile.full_name = str(full_name) if full_name else None
        return profile

    async def render_text(self, user_id: int) -> str:
        """无法使用小程序时的文字版资料，不显示已关闭的功能。"""
        user = await self.telegram_repo.get_or_create(user_id)
        profile = await self._describe(user, is_group_member=True)
        lines = ["👤 **个人信息**", "", f"**Telegram ID**: `{profile.id}`"]
        if profile.enable_points:
            lines.append(f"**积分**: `{profile.score}`")
        if profile.enable_points_checkin:
            lines.append(f"**连续签到**: `{profile.consecutive_checkin_count}` 天")
            lines.append(f"**累计签到**: `{profile.checkin_count}` 天")
        lines.append(f"**警告**: `{profile.warning_count}` 次")
        if profile.media_accounts:
            lines += ["", "**媒体账户**"]
        for account in profile.media_accounts:
            lines.append(
                f"- {account.server_name}: {account.media_name} ({account.status_text})"
            )
            if account.enable_watch_time:
                lines.append(
                    f"  有效播放时长: 本周期 {account.cycle_watch_time_seconds // 60} 分钟"
                    f" / 累计 {account.total_watch_time_seconds // 60} 分钟"
                )
            if account.enable_traffic:
                quota = (
                    format_traffic_bytes(account.traffic_quota_bytes)
                    if account.traffic_limited
                    else "不限"
                )
                pack = account.traffic_pack_bytes
                note = f"（含流量包 {format_traffic_bytes(pack)}）" if pack else ""
                used = format_traffic_bytes(account.cycle_traffic_bytes)
                lines.append(f"  流量用量: {used} / {quota}{note}")
        return "\n".join(lines)

    async def _is_in_group(self, user_id: int) -> bool:
        with contextlib.suppress(Exception):
            return bool(await self.app.state.telethon_client.get_participant(user_id))
        return False

    async def _describe(
        self,
        user: TelegramUser,
        *,
        is_group_member: bool,
        blocks: Mapping[int, ServerBlock] | None = None,
    ) -> UserInfoDto:
        """各处共用的资料。

        Args:
            user: 要展示的用户。
            is_group_member: 是否为已通过验证的群成员。
            blocks: 各服务器上的停用情况，以服务器 ID 为键；不检查时省略。
        """
        economy = await _Economy.load(self.telegram_repo)
        servers = {server.id: server for server in await self.server_repo.get_all()}
        blocks = blocks or {}
        accounts = [
            _describe_account(account, server, economy, blocks.get(account.server_id))
            for account in user.media_users
            if (server := servers.get(account.server_id))
        ]
        registered = {account.server_id for account in user.media_users}
        switches: dict[str, Any] = {**economy.switches}
        return UserInfoDto(
            id=user.id,
            score=user.score,
            checkin_count=user.checkin_count,
            consecutive_checkin_count=user.current_consecutive_checkin_count,
            warning_count=user.warning_count,
            renew_score=economy.price("renew"),
            base_renew_score=economy.base_score,
            register_score=economy.price("register"),
            generate_code_score=economy.price("generate_code"),
            points_discount=_describe_discount(economy.discount),
            is_admin=user.id in self.app.state.admin_ids,
            is_group_member=is_group_member,
            cycle_watch_time_seconds=sum(a.cycle_watch_time_seconds for a in accounts),
            total_watch_time_seconds=sum(a.total_watch_time_seconds for a in accounts),
            enable_points=economy.points_enabled,
            enable_watch_time=economy.watch_time_enabled,
            enable_traffic=economy.traffic_enabled,
            **switches,
            media_accounts=accounts,
            available_servers=[
                _describe_available_server(
                    server, user.score, economy, is_group_member=is_group_member
                )
                for server in await self.server_repo.get_all_enabled()
                if server.server_type in MEDIA_SERVER_TYPES
                and server.id not in registered
            ],
        )

    async def _add_entries(self, profile: UserInfoDto) -> None:
        """补上群成员首页的榜单、红包、抽奖与盲盒入口。"""
        app, session = self.app, self.session
        profile.leaderboards = list(
            await LeaderboardService(app, session).available_boards()
        )
        profile.show_red_packets = await RedPacketService(app, session).is_visible_to(
            profile.id
        )
        profile.show_lotteries = (
            profile.is_admin or await LotteryRepository(session).has_any()
        )
        profile.show_blind_boxes = await BlindBoxService(app, session).is_visible_to(
            profile.id
        )

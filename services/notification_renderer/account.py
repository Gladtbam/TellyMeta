"""账号生命周期、流量配额与操作回执卡片。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar, Literal

from core.telegram_message import TelegramMessage
from core.time_utils import format_local
from models.events import NotificationEvent
from models.nginx import format_traffic_bytes
from services.notification_renderer.base import (
    EffectiveEconomyContext,
    RenderedNotification,
    _format_bullet_preview,
    _format_duration_seconds,
    _make_rendered,
    _truncate_text,
)


@dataclass(frozen=True, slots=True)
class PreExpiryReminderPayload:
    """媒体账号临近到期提醒载荷（PRE_EXPIRY_REMINDER）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.PRE_EXPIRY_REMINDER

    server_name: str
    media_name: str
    expires_at: datetime
    auto_renew_enabled: bool = False
    watch_eligible: bool = False
    watch_status_text: str = ""
    points_renew_score: int | None = None
    user_score: int | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class AutoRenewSuccessPayload:
    """媒体账号自动续期成功通知载荷（AUTO_RENEW_SUCCESS）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.AUTO_RENEW_SUCCESS

    server_name: str
    media_name: str
    expires_at: datetime
    renew_channel: Literal["watch_time", "points"] = "watch_time"
    cost_score: int = 0
    remaining_score: int | None = None
    is_traffic_suspended: bool = False
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class AutoRenewFailedPayload:
    """媒体账号自动续期失败通知载荷（AUTO_RENEW_FAILED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.AUTO_RENEW_FAILED

    server_name: str
    media_name: str
    expires_at: datetime
    reason: str = ""
    grace_days: int = 7
    required_score: int | None = None
    user_score: int | None = None
    watch_status_text: str = ""
    will_ban: bool = True
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class ExpiryBanPayload:
    """媒体账号过期封禁通知载荷（EXPIRY_BAN，遵循 ADR-0002）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.EXPIRY_BAN

    server_name: str
    media_name: str
    expires_at: datetime
    delete_at: datetime | None = None
    grace_days: int = 7
    points_renew_score: int | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class GraceDeleteReminderPayload:
    """宽限期删号前最终预警载荷（GRACE_DELETE_REMINDER，遵循 ADR-0002）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.GRACE_DELETE_REMINDER

    server_name: str
    media_name: str
    delete_at: datetime
    remaining_hours: int = 24
    grace_days: int = 7
    points_renew_score: int | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class SecurityLockedPayload:
    """媒体账号安全锁定通知载荷（SECURITY_LOCKED），同一用户的多个账号合并为一条。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SECURITY_LOCKED

    accounts: Sequence[str]
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class LoginLockedPayload:
    """多次输错密码导致账号被锁定的通知载荷（LOGIN_LOCKED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.LOGIN_LOCKED

    server_name: str
    media_name: str
    # 服务器会自行解除锁定（Emby）；否则账号一直不可用，直至重置密码或由管理员解除（Jellyfin）
    is_temporary: bool
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class AccountDeletedPayload:
    """媒体账号正式删除确认通知载荷（ACCOUNT_DELETED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.ACCOUNT_DELETED

    server_name: str
    media_name: str
    reason: str = "过期封禁宽限期届满未续期"
    deleted_at: datetime | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class WatchTimeRenewalEligiblePayload:
    """同周期首次达到时长保活续期门槛祝贺载荷（WATCH_TIME_RENEWAL_ELIGIBLE）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.WATCH_TIME_RENEWAL_ELIGIBLE

    server_name: str
    media_name: str
    watched_seconds: int
    threshold_seconds: int
    expires_at: datetime
    auto_renew_enabled: bool = False
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class BillingCycleResetPayload:
    """媒体账号锚定自然月周期重置通知载荷（BILLING_CYCLE_RESET）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.BILLING_CYCLE_RESET

    server_name: str
    media_name: str
    reset_at: datetime
    next_reset_at: datetime | None = None
    cleared_pack_bytes: int = 0
    cleared_adjustment_bytes: int = 0
    new_quota_bytes: int = 0
    unsuspended_traffic: bool = False
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class TrafficQuota80Payload:
    """流量配额 80% 预警通知载荷（TRAFFIC_QUOTA_80）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.TRAFFIC_QUOTA_80

    server_name: str
    media_name: str
    used_bytes: int
    quota_bytes: int
    pack_remaining_bytes: int = 0
    next_reset_at: datetime | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class TrafficQuota100Payload:
    """基础流量配额 100% 耗尽软告警通知载荷（TRAFFIC_QUOTA_100）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.TRAFFIC_QUOTA_100

    server_name: str
    media_name: str
    used_bytes: int
    quota_bytes: int
    pack_remaining_bytes: int = 0
    next_reset_at: datetime | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class TrafficAutoSuspendedPayload:
    """流量耗尽触发超流停用通知载荷（TRAFFIC_AUTO_SUSPENDED，遵循 ADR-0002）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.TRAFFIC_AUTO_SUSPENDED

    server_name: str
    media_name: str
    used_bytes: int
    quota_bytes: int
    pack_remaining_bytes: int = 0
    next_reset_at: datetime | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


UnsuspendReason = Literal[
    "traffic_pack", "cycle_reset", "admin_adjust", "server_policy_change"
]


@dataclass(frozen=True, slots=True)
class TrafficUnsuspendedPayload:
    """超流停用解除通知载荷（TRAFFIC_UNSUSPENDED，覆盖四条恢复路径）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.TRAFFIC_UNSUSPENDED

    server_name: str
    media_name: str
    recovery_reason: UnsuspendReason
    added_bytes: int = 0
    total_pack_bytes: int = 0
    adjustment_bytes: int = 0
    reset_cycle_usage: bool = False
    next_reset_at: datetime | None = None
    still_expiry_banned: bool = False
    still_security_locked: bool = False
    still_admin_suspended: bool = False
    detail: str = ""
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class AdminUserActionPayload:
    """管理员对用户/媒体账号惩罚、调额或封删动作回执与审计载荷（ADMIN_USER_ACTION）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.ADMIN_USER_ACTION

    action_type: Literal[
        "warn",
        "score_adjust",
        "traffic_adjust",
        "ban",
        "kick",
        "delete",
        "suspend",
        "restore",
        "other",
    ]
    target_user_id: int
    target_user_name: str = ""
    operator_name: str = "管理员"
    server_name: str | None = None
    media_name: str | None = None
    reason: str = ""
    warning_count: int | None = None
    cleared_messages: int = 0
    score_delta: int | None = None
    current_score: int | None = None
    traffic_delta_bytes: int | None = None
    reset_cycle_usage: bool = False
    unsuspended_traffic: bool = False
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class SelfActionReceiptPayload:
    """用户自助操作脱敏回执载荷（SELF_ACTION_RECEIPT，严禁携带明文密码或激活码）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SELF_ACTION_RECEIPT

    action_type: Literal[
        "register",
        "renew",
        "reset_password",
        "redeem_code",
        "other",
    ]
    server_name: str | None = None
    media_name: str | None = None
    summary: str = ""
    expires_at: datetime | None = None
    cost_score: int = 0
    added_traffic_bytes: int = 0
    auto_renew_enabled: bool | None = None
    code_kind: Literal["signup", "renew"] | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


def _build_paid_renew_methods(
    economy: EffectiveEconomyContext,
    *,
    points_renew_score: int | None = None,
) -> str:
    """按 ADR-0004 构建当前允许的手动续期方式描述，关闭积分时绝不暴露积分字样。"""
    if economy.effective_points_renew:
        if points_renew_score is not None and points_renew_score > 0:
            return f"积分（需 {points_renew_score} 积分）或激活码"
        return "积分或激活码"
    return "激活码"


def _build_traffic_pack_guidance(economy: EffectiveEconomyContext) -> str:
    """按 ADR-0004 构建超流恢复操作提示；买包未同时开放时仅引导管理员调额或等待重置。"""
    if economy.effective_traffic_pack:
        return "可在 Mini App 使用积分兑换流量包立即恢复，或等待下次账期重置/联系管理员临时调额后解除。"
    return "请联系管理员临时调额恢复，或等待下一次账期重置后自动解除。"


def _render_pre_expiry_reminder(
    payload: PreExpiryReminderPayload,
) -> RenderedNotification:
    """渲染 PRE_EXPIRY_REMINDER 临近到期提醒，严格遵守 ADR-0004 动态隐藏关闭体系。"""
    exp_str = format_local(payload.expires_at, "%Y-%m-%d %H:%M:%S")
    watch_open = payload.economy.effective_watch_time_renewal
    points_open = payload.economy.effective_points_renew
    paid_methods = _build_paid_renew_methods(
        payload.economy, points_renew_score=payload.points_renew_score
    )

    if payload.auto_renew_enabled:
        if watch_open and payload.watch_eligible:
            hint_line = "已开启自动续期：当前观看度已达 100%，到期将自动免费续期。"
        elif watch_open:
            status_part = (
                f"当前{payload.watch_status_text}；"
                if payload.watch_status_text
                else ""
            )
            if points_open:
                if (
                    payload.points_renew_score is not None
                    and payload.user_score is not None
                ):
                    if payload.user_score >= payload.points_renew_score:
                        score_clause = (
                            f"否则将自动消耗 {payload.points_renew_score} 积分续期"
                            f"（当前积分 {payload.user_score}，充足）。"
                        )
                    else:
                        score_clause = (
                            f"且当前积分不足（需 {payload.points_renew_score} 积分，当前 {payload.user_score}）；"
                            "请在到期前继续观影达标、补充积分或使用激活码续期，以免过期封禁。"
                        )
                else:
                    score_clause = "未达标时将尝试使用积分自动续期。"
                hint_line = f"已开启自动续期：{status_part}若到期前观看度达 100% 将免费续期，{score_clause}"
            else:
                hint_line = f"已开启自动续期：{status_part}请在到期前继续观影达 100%（到期后自动免费续期）或使用激活码手动续期。"
        elif points_open:
            if (
                payload.points_renew_score is not None
                and payload.user_score is not None
            ):
                if payload.user_score >= payload.points_renew_score:
                    hint_line = (
                        f"已开启自动续期：到期时将自动消耗 {payload.points_renew_score} 积分续期"
                        f"（当前积分 {payload.user_score}，充足）。"
                    )
                else:
                    hint_line = (
                        f"已开启自动续期，但当前积分不足（需 {payload.points_renew_score} 积分，当前 {payload.user_score}），"
                        "请在到期前补充积分或使用激活码续期，以免过期封禁。"
                    )
            else:
                hint_line = "已开启自动续期：到期时将尝试使用积分自动续期。"
        else:
            hint_line = "已开启自动续期，但当前服务器暂未开放可自动触发的续期条件，请及时使用激活码手动续期，以免过期封禁。"
    elif watch_open and payload.watch_eligible:
        hint_line = "当前观看度已达 100%，可前往 Mini App 免费续期。"
    elif watch_open:
        status_part = (
            f"保活进度: {payload.watch_status_text}，"
            if payload.watch_status_text
            else ""
        )
        hint_line = f"{status_part}可在到期前继续观影达标或使用{paid_methods}续期。"
    else:
        hint_line = f"请前往 Mini App 使用{paid_methods}及时续期，以免过期封禁。"

    html_text = TelegramMessage.render_html(
        t"""\
        ⏰ <b>媒体账号临近到期提醒</b>

        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        到期时间: <code>{exp_str}</code>
        {hint_line}""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.PRE_EXPIRY_REMINDER,
        title=f"临近到期提醒：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_auto_renew_success(
    payload: AutoRenewSuccessPayload,
) -> RenderedNotification:
    """渲染 AUTO_RENEW_SUCCESS 自动续期成功回执，遵循 ADR-0002 与 ADR-0004。"""
    exp_str = format_local(payload.expires_at, "%Y-%m-%d %H:%M:%S")
    if payload.renew_channel == "watch_time":
        if payload.economy.effective_watch_time_renewal:
            if payload.economy.points_enabled:
                method_line = "续期方式: <code>时长保活免积分续期（消耗积分: 0）</code>"
            else:
                method_line = "续期方式: <code>时长保活自动免费续期</code>"
        else:
            method_line = "续期方式: <code>自动免费续期</code>"
    elif payload.economy.effective_points_renew:
        remaining_part = (
            f"（剩余 {payload.remaining_score} 积分）"
            if payload.remaining_score is not None
            else ""
        )
        method_line = TelegramMessage.render_html(
            t"消耗积分: <code>{payload.cost_score}</code>（积分自动续期）{remaining_part}"
        )
    else:
        method_line = "续期方式: <code>自动续期完成</code>"

    traffic_note = ""
    if payload.is_traffic_suspended and payload.economy.traffic_enabled:
        traffic_note = TelegramMessage.render_html(
            t"提示: 账号当前仍处于超流停用状态（不会触发删号），{_build_traffic_pack_guidance(payload.economy)}"
        )

    html_text = TelegramMessage.render_html(
        t"""\
        ✅ <b>自动续期成功</b>

        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        {method_line:raw}
        有效期延长至: <code>{exp_str}</code>
        {traffic_note:raw}""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.AUTO_RENEW_SUCCESS,
        title=f"自动续期成功：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_auto_renew_failed(payload: AutoRenewFailedPayload) -> RenderedNotification:
    """渲染 AUTO_RENEW_FAILED 自动续期失败通知（遵循 ADR-0002 与 ADR-0004）。"""
    exp_str = format_local(payload.expires_at, "%Y-%m-%d %H:%M:%S")
    watch_open = payload.economy.effective_watch_time_renewal
    points_open = payload.economy.effective_points_renew

    detail_lines: list[str] = []
    if payload.reason.strip():
        detail_lines.append(
            TelegramMessage.render_html(
                t"失败原因: {_truncate_text(payload.reason, 240)}"
            )
        )
    else:
        if watch_open and payload.watch_status_text:
            detail_lines.append(
                TelegramMessage.render_html(t"保活进度: {payload.watch_status_text}")
            )
        if points_open and payload.required_score is not None:
            if payload.user_score is not None:
                detail_lines.append(
                    TelegramMessage.render_html(
                        t"续期条件: 需 <code>{payload.required_score}</code> 积分（当前 <code>{payload.user_score}</code> 积分）"
                    )
                )
            else:
                detail_lines.append(
                    TelegramMessage.render_html(
                        t"续期条件: 需 <code>{payload.required_score}</code> 积分"
                    )
                )
        if not detail_lines:
            detail_lines.append("失败原因: 暂未满足当前服务器开放的自动续期条件")

    paid_methods = _build_paid_renew_methods(
        payload.economy, points_renew_score=payload.required_score
    )
    if payload.will_ban:
        action_hint = f"账号到期后将进入过期封禁与 {max(0, int(payload.grace_days))} 天删除宽限期，请及时使用{paid_methods}续期。"
    else:
        action_hint = f"请及时使用{paid_methods}完成续期，以免过期封禁。"

    detail_block = "\n".join(detail_lines)
    html_text = TelegramMessage.render_html(
        t"""\
        ⚠️ <b>自动续期失败</b>

        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        到期时间: <code>{exp_str}</code>
        {detail_block:raw}

        {action_hint}""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.AUTO_RENEW_FAILED,
        title=f"自动续期失败：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_expiry_ban(payload: ExpiryBanPayload) -> RenderedNotification:
    """渲染 EXPIRY_BAN 过期封禁通知（严格遵守 ADR-0002：绝不提及流量/超流）。"""
    exp_str = format_local(payload.expires_at, "%Y-%m-%d %H:%M:%S")
    grace_days = max(0, int(payload.grace_days))
    delete_line = (
        TelegramMessage.render_html(
            t"预计清理时间: <code>{format_local(payload.delete_at, '%Y-%m-%d %H:%M:%S')}</code>"
        )
        if payload.delete_at is not None
        else ""
    )
    paid_methods = _build_paid_renew_methods(
        payload.economy, points_renew_score=payload.points_renew_score
    )
    html_text = TelegramMessage.render_html(
        t"""\
        🚫 <b>媒体账号已过期封禁</b>

        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        到期时间: <code>{exp_str}</code>
        删除宽限期: <code>{grace_days} 天</code>
        {delete_line:raw}

        您的媒体账号因有效期到期未续期已被禁用并进入删号宽限期。请在宽限期内前往 Mini App 使用{paid_methods}续期，续期成功后将自动恢复访问权限。""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.EXPIRY_BAN,
        title=f"账号已过期封禁：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_expiry_ban_for_admin(
    payload: ExpiryBanPayload, user_id: int, user_name: str
) -> RenderedNotification:
    """渲染 EXPIRY_BAN 的管理员版本。"""
    exp_str = format_local(payload.expires_at, "%Y-%m-%d %H:%M:%S")
    delete_line = (
        TelegramMessage.render_html(
            t"预计删除时间: <code>{format_local(payload.delete_at, '%Y-%m-%d %H:%M:%S')}</code>"
        )
        if payload.delete_at is not None
        else ""
    )
    html_text = TelegramMessage.render_html(
        t"""\
        🚫 <b>用户媒体账号已过期封禁</b>

        用户: <a href="tg://user?id={user_id}">{user_name}</a> (<code>{user_id}</code>)
        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        到期时间: <code>{exp_str}</code>
        {delete_line:raw}

        该账号到期未续期，已自动停用。用户在删除前续期即可恢复，逾期将自动删除。""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.EXPIRY_BAN,
        title=f"用户账号已过期封禁：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
    )


def _render_grace_delete_reminder(
    payload: GraceDeleteReminderPayload,
) -> RenderedNotification:
    """渲染 GRACE_DELETE_REMINDER 宽限期删号前最后提醒（严格遵守 ADR-0002 与 ADR-0004）。"""
    delete_str = format_local(payload.delete_at, "%Y-%m-%d %H:%M:%S")
    hours = max(1, int(payload.remaining_hours))
    grace_days = max(0, int(payload.grace_days))
    paid_methods = _build_paid_renew_methods(
        payload.economy, points_renew_score=payload.points_renew_score
    )
    html_text = TelegramMessage.render_html(
        t"""\
        🚨 <b>过期账号即将永久删除（最后提醒）</b>

        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        宽限期长度: <code>{grace_days} 天</code>
        预计删除时间: <code>{delete_str}</code>（约 {hours} 小时后）

        您的媒体账号处于过期封禁宽限期，若未在删除前完成续期将被永久清理且无法恢复。请尽快前往 Mini App 使用{paid_methods}续期。""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.GRACE_DELETE_REMINDER,
        title=f"删号最后提醒：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_security_locked(payload: SecurityLockedPayload) -> RenderedNotification:
    """渲染 SECURITY_LOCKED 安全锁定通知，说明原因与自助解除方式。"""
    accounts_block = _format_bullet_preview(payload.accounts, label="受影响账号")
    html_text = TelegramMessage.render_html(
        t"""\
        🔒 <b>媒体账号已安全锁定</b>

        {accounts_block:raw}

        为防范媒体服务器数据泄露，管理员已临时停用全部媒体账号，您的有效期与数据不受影响。

        <b>恢复方法：</b>在 Mini App 中进入该账号，点击「重置密码」，使用新密码登录即可。
        请勿改回旧密码；若其他网站使用了相同密码，也请一并修改。

        用户名也可能已经泄露，每个账号可以在同一页面免费修改一次。""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.SECURITY_LOCKED,
        title="媒体账号已安全锁定，请重置密码",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_login_locked(payload: LoginLockedPayload) -> RenderedNotification:
    """渲染 LOGIN_LOCKED 登录锁定通知，说明原因与自助解除方式。"""
    if payload.is_temporary:
        cause = "因多次输错密码，媒体服务器暂时不允许此账号登录，通常几分钟内自动解除。"
        method = "忘记密码"
    else:
        cause = "因多次输错密码，此账号已被媒体服务器停用，您的有效期与数据不受影响。"
        method = "恢复方法"
    html_text = TelegramMessage.render_html(
        t"""\
        🔒 <b>媒体账号已被登录锁定</b>

        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>

        {cause}

        <b>{method}：</b>在 Mini App 中进入该账号，点击「重置密码」，使用新密码登录即可。其他设备上保存的旧密码也要更新，否则可能再次被锁定。

        如果不是您本人在登录，可能有人在猜测您的密码，请不要使用简单的密码。""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.LOGIN_LOCKED,
        title=f"媒体账号已被登录锁定：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_account_deleted(payload: AccountDeletedPayload) -> RenderedNotification:
    """渲染 ACCOUNT_DELETED 媒体账号永久删除确认通知。"""
    deleted_line = (
        TelegramMessage.render_html(
            t"清理时间: <code>{format_local(payload.deleted_at, '%Y-%m-%d %H:%M:%S')}</code>"
        )
        if payload.deleted_at is not None
        else ""
    )
    reason_text = payload.reason.strip() or "过期封禁宽限期届满未续期"
    html_text = TelegramMessage.render_html(
        t"""\
        🗑️ <b>媒体账号已删除</b>

        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        删除原因: <code>{reason_text}</code>
        {deleted_line:raw}

        对应媒体服务器账户及本地绑定记录已清理。如需继续使用，可在服务器开放注册时重新注册。""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.ACCOUNT_DELETED,
        title=f"媒体账号已删除：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_account_deleted_for_admin(
    payload: AccountDeletedPayload, user_id: int, user_name: str
) -> RenderedNotification:
    """渲染 ACCOUNT_DELETED 的管理员版本。"""
    deleted_line = (
        TelegramMessage.render_html(
            t"删除时间: <code>{format_local(payload.deleted_at, '%Y-%m-%d %H:%M:%S')}</code>"
        )
        if payload.deleted_at is not None
        else ""
    )
    reason_text = payload.reason.strip() or "过期封禁宽限期届满未续期"
    html_text = TelegramMessage.render_html(
        t"""\
        🗑️ <b>用户媒体账号已删除</b>

        用户: <a href="tg://user?id={user_id}">{user_name}</a> (<code>{user_id}</code>)
        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        删除原因: <code>{reason_text}</code>
        {deleted_line:raw}

        媒体服务器上的账户和本地绑定记录已自动清理。""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.ACCOUNT_DELETED,
        title=f"用户媒体账号已删除：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
    )


def _render_watch_time_renewal_eligible(
    payload: WatchTimeRenewalEligiblePayload,
) -> RenderedNotification:
    """渲染 WATCH_TIME_RENEWAL_ELIGIBLE 保活达标祝贺通知（遵守 ADR-0004）。"""
    watched_str = _format_duration_seconds(payload.watched_seconds)
    threshold_str = _format_duration_seconds(payload.threshold_seconds)
    exp_str = format_local(payload.expires_at, "%Y-%m-%d %H:%M:%S")
    free_phrase = "免积分续期" if payload.economy.points_enabled else "免费续期"
    action_hint = (
        f"您已开启自动续期，系统将在到期时自动为您执行{free_phrase}；也可随时前往 Mini App 提前确认续期。"
        if payload.auto_renew_enabled
        else f"您可前往 Mini App 立即使用{free_phrase}延长账号有效期，也可开启自动续期。"
    )
    html_text = TelegramMessage.render_html(
        t"""\
        🎉 <b>保活续期条件已达标</b>

        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        当前有效观看: <code>{watched_str}</code> / <code>{threshold_str}</code>（100%）
        当前有效期至: <code>{exp_str}</code>

        {action_hint}""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.WATCH_TIME_RENEWAL_ELIGIBLE,
        title=f"保活续期达标：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_billing_cycle_reset(
    payload: BillingCycleResetPayload,
) -> RenderedNotification:
    """渲染 BILLING_CYCLE_RESET 账期重置通知（严格按 ADR-0004 裁剪流量/积分/时长文案）。"""
    reset_str = format_local(payload.reset_at, "%Y-%m-%d %H:%M:%S")
    next_line = (
        TelegramMessage.render_html(
            t"下次重置时间: <code>{format_local(payload.next_reset_at, '%Y-%m-%d %H:%M:%S')}</code>"
        )
        if payload.next_reset_at is not None
        else ""
    )

    extra_lines: list[str] = []
    if payload.economy.traffic_enabled:
        quota_label = (
            format_traffic_bytes(payload.new_quota_bytes)
            if payload.new_quota_bytes > 0
            else "不限流"
        )
        extra_lines.append(
            TelegramMessage.render_html(
                t"新周期基础流量配额: <code>{quota_label}</code>"
            )
        )
        if payload.cleared_pack_bytes > 0 and payload.economy.points_enabled:
            extra_lines.append(
                TelegramMessage.render_html(
                    t"当期流量包清零: <code>{format_traffic_bytes(payload.cleared_pack_bytes)}</code>"
                )
            )
        if payload.cleared_adjustment_bytes != 0:
            extra_lines.append(
                TelegramMessage.render_html(
                    t"当期临时调额已归零: <code>{format_traffic_bytes(abs(payload.cleared_adjustment_bytes))}</code>"
                )
            )
        if payload.unsuspended_traffic:
            extra_lines.append("状态恢复: <code>超流停用已随新周期自动解除</code>")

    extra_block = "\n".join(extra_lines)
    html_text = TelegramMessage.render_html(
        t"""\
        🔄 <b>账期重置通知</b>

        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        本次重置时间: <code>{reset_str}</code>
        {next_line:raw}
        {extra_block:raw}

        新的统计周期已开始，祝您观影愉快！""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.BILLING_CYCLE_RESET,
        title=f"账期已重置：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_traffic_quota_alert_card(
    event: NotificationEvent,
    *,
    header_html: str,
    summary_title: str,
    server_name: str,
    media_name: str,
    used_bytes: int,
    quota_bytes: int,
    pack_remaining_bytes: int,
    next_reset_at: datetime | None,
    footer_text: str,
    economy: EffectiveEconomyContext,
    action_url: str | None,
) -> RenderedNotification:
    """共享渲染流量配额 80%/100% 预警与超流自动停用通知卡片。"""
    used_str = format_traffic_bytes(used_bytes)
    quota_str = format_traffic_bytes(quota_bytes) if quota_bytes > 0 else "不限"
    pack_line = (
        TelegramMessage.render_html(
            t"\n当期流量包余量: <code>{format_traffic_bytes(pack_remaining_bytes)}</code>"
        )
        if pack_remaining_bytes > 0 and economy.effective_traffic_pack
        else ""
    )
    reset_str = (
        format_local(next_reset_at, "%Y-%m-%d %H:%M")
        if next_reset_at is not None
        else "待下个账期同步"
    )
    html_text = TelegramMessage.render_html(
        t"""\
        {header_html:raw}

        服务器: <code>{server_name}</code>
        媒体账号: <code>{media_name}</code>
        本周期已用: <code>{used_str}</code> / <code>{quota_str}</code>{pack_line:raw}
        下次重置时间: <code>{reset_str}</code>

        {footer_text}""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        event,
        title=f"{summary_title}：{server_name} / {media_name}",
        telegram_html=html_text,
        action_url=action_url or "miniapp.html?tab=accounts#accounts",
    )


def _render_traffic_quota_80(payload: TrafficQuota80Payload) -> RenderedNotification:
    """渲染 TRAFFIC_QUOTA_80 流量预警通知。"""
    pack_hint = (
        "若需补充额度可前往 Mini App 使用积分兑换流量包。"
        if payload.economy.effective_traffic_pack
        else "请注意合理规划观影清晰度。"
    )
    return _render_traffic_quota_alert_card(
        NotificationEvent.TRAFFIC_QUOTA_80,
        header_html="⚠️ <b>流量配额预警（已用达 80%）</b>",
        summary_title="流量配额预警 (80%)",
        server_name=payload.server_name,
        media_name=payload.media_name,
        used_bytes=payload.used_bytes,
        quota_bytes=payload.quota_bytes,
        pack_remaining_bytes=payload.pack_remaining_bytes,
        next_reset_at=payload.next_reset_at,
        footer_text=pack_hint,
        economy=payload.economy,
        action_url=payload.action_url,
    )


def _render_traffic_quota_100(payload: TrafficQuota100Payload) -> RenderedNotification:
    """渲染 TRAFFIC_QUOTA_100 基础流量耗尽软告警通知。"""
    pack_hint = (
        "您可在 Mini App 使用积分兑换当期流量包补充额度。"
        if payload.economy.effective_traffic_pack
        else "请注意控制播放码率，等待账期重置后将自动清零。"
    )
    return _render_traffic_quota_alert_card(
        NotificationEvent.TRAFFIC_QUOTA_100,
        header_html="🚨 <b>基础流量配额已耗尽（100%）</b>",
        summary_title="流量配额耗尽 (100%)",
        server_name=payload.server_name,
        media_name=payload.media_name,
        used_bytes=payload.used_bytes,
        quota_bytes=payload.quota_bytes,
        pack_remaining_bytes=payload.pack_remaining_bytes,
        next_reset_at=payload.next_reset_at,
        footer_text=f"当前处于软告警模式，暂不会触发停用与删号。{pack_hint}",
        economy=payload.economy,
        action_url=payload.action_url,
    )


def _render_traffic_auto_suspended(
    payload: TrafficAutoSuspendedPayload,
) -> RenderedNotification:
    """渲染 TRAFFIC_AUTO_SUSPENDED 超流自动停用通知（严格遵循 ADR-0002 与 ADR-0004）。"""
    guidance = _build_traffic_pack_guidance(payload.economy)
    return _render_traffic_quota_alert_card(
        NotificationEvent.TRAFFIC_AUTO_SUSPENDED,
        header_html="⛔ <b>流量已耗尽（100%），账号已超流停用</b>",
        summary_title="账号已超流停用",
        server_name=payload.server_name,
        media_name=payload.media_name,
        used_bytes=payload.used_bytes,
        quota_bytes=payload.quota_bytes,
        pack_remaining_bytes=payload.pack_remaining_bytes,
        next_reset_at=payload.next_reset_at,
        footer_text=(
            "本周期可用流量额度已耗尽，播放权限已临时停用（仅限制继续播放，不会触发删号）。"
            f"{guidance}"
        ),
        economy=payload.economy,
        action_url=payload.action_url,
    )


_UNSUSPEND_REASON_META: dict[str, tuple[str, str]] = {
    "traffic_pack": ("✅ 流量包已生效，超流停用已解除", "流量包兑换解封"),
    "cycle_reset": ("✅ 账期重置完成，超流停用已解除", "账期重置自动解封"),
    "admin_adjust": ("✅ 管理员调额生效，超流停用已解除", "管理员当期临时调额解封"),
    "server_policy_change": (
        "✅ 服务器限流策略变更，超流停用已解除",
        "服务器限流策略变更自动解封",
    ),
}


def _render_traffic_unsuspended(
    payload: TrafficUnsuspendedPayload,
) -> RenderedNotification:
    """渲染 TRAFFIC_UNSUSPENDED 超流停用解除通知，覆盖 4 类恢复路径与双状态隔离。"""
    header_title, reason_label = _UNSUSPEND_REASON_META.get(
        payload.recovery_reason,
        ("✅ 超流停用已解除", "流量额度恢复"),
    )
    reset_note = (
        f"{format_local(payload.next_reset_at, '%Y-%m-%d %H:%M')} 账期重置时清零"
        if payload.next_reset_at is not None
        else "本周期重置时清零"
    )
    detail_lines: list[str] = [
        TelegramMessage.render_html(t"解除原因: <code>{reason_label}</code>")
    ]
    if payload.recovery_reason == "traffic_pack":
        pack_noun = "流量包" if payload.economy.points_enabled else "当期额外流量"
        if payload.added_bytes > 0:
            detail_lines.append(
                TelegramMessage.render_html(
                    t"本次增加: <code>+{format_traffic_bytes(payload.added_bytes)}</code>"
                )
            )
        if payload.total_pack_bytes > 0:
            detail_lines.append(
                TelegramMessage.render_html(
                    t"当期{pack_noun}余额: <code>{format_traffic_bytes(payload.total_pack_bytes)}</code>"
                )
            )
        detail_lines.append(
            TelegramMessage.render_html(
                t"有效说明: <code>仅限当前账期使用，将于 {reset_note}</code>"
            )
        )
    elif payload.recovery_reason == "cycle_reset":
        detail_lines.append(
            TelegramMessage.render_html(
                t"周期说明: <code>已进入新账期，当期流量用量已清零（下次重置: {reset_note}）</code>"
            )
        )
    elif payload.recovery_reason == "admin_adjust":
        if payload.adjustment_bytes != 0:
            sign = "+" if payload.adjustment_bytes > 0 else "-"
            detail_lines.append(
                TelegramMessage.render_html(
                    t"当期临时调额: <code>{sign}{format_traffic_bytes(abs(payload.adjustment_bytes))}</code>"
                )
            )
        if payload.reset_cycle_usage:
            detail_lines.append("当期用量: <code>已由管理员清零</code>")
        detail_lines.append(
            TelegramMessage.render_html(
                t"有效说明: <code>仅当期生效，将于 {reset_note}</code>"
            )
        )
    elif payload.recovery_reason == "server_policy_change":
        detail_lines.append(
            "策略说明: <code>管理员提高了配额或关闭了超流自动停用/限流开关</code>"
        )

    if payload.detail.strip():
        detail_lines.append(
            TelegramMessage.render_html(
                t"补充说明: {_truncate_text(payload.detail, 200)}"
            )
        )

    remaining = [
        (label, remedy)
        for active, label, remedy in (
            (payload.still_admin_suspended, "管理员停用", "联系管理员"),
            (payload.still_security_locked, "安全锁定", "重置密码"),
            (payload.still_expiry_banned, "过期封禁", "续期"),
        )
        if active
    ]
    if remaining:
        labels = "与".join(label for label, _ in remaining)
        remedies = "并".join(remedy for _, remedy in remaining)
        status_footer = f"超流停用标记已清除；但该账号当前仍处于{labels}状态，需{remedies}后才能恢复播放。"
    else:
        status_footer = "超流停用不会触发删号，您的播放权限已恢复，祝观影愉快！"
    detail_block = "\n".join(detail_lines)
    html_text = TelegramMessage.render_html(
        t"""\
        <b>{header_title}</b>

        服务器: <code>{payload.server_name}</code>
        媒体账号: <code>{payload.media_name}</code>
        {detail_block:raw}

        {status_footer}""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.TRAFFIC_UNSUSPENDED,
        title=f"超流停用已解除：{payload.server_name} / {payload.media_name}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


_ADMIN_ACTION_LABELS: dict[str, tuple[str, str]] = {
    "warn": ("⚠️", "管理员警告通知"),
    "score_adjust": ("💠", "管理员积分调整通知"),
    "traffic_adjust": ("📶", "管理员当期流量调额通知"),
    "ban": ("🚫", "管理员账号封禁通知"),
    "kick": ("👢", "管理员移出群组通知"),
    "delete": ("🗑️", "管理员删除账号通知"),
    "suspend": ("⛔", "管理员停用媒体账号通知"),
    "restore": ("✅", "管理员恢复媒体账号通知"),
    "other": ("🛡️", "管理员账号管理回执"),
}


def _render_admin_user_action(payload: AdminUserActionPayload) -> RenderedNotification:
    """渲染 ADMIN_USER_ACTION 管理员操作回执与审计（遵守 ADR-0004 与零明文凭据）。"""
    emoji, header = _ADMIN_ACTION_LABELS.get(
        payload.action_type, ("🛡️", "管理员账号管理回执")
    )
    if (
        payload.action_type == "score_adjust" and not payload.economy.points_enabled
    ) or (
        payload.action_type == "traffic_adjust" and not payload.economy.traffic_enabled
    ):
        header = "管理员账号状态调整通知"

    user_display = payload.target_user_name or str(payload.target_user_id)
    lines: list[str] = [
        TelegramMessage.render_html(
            t'目标用户: <a href="tg://user?id={payload.target_user_id}">{user_display}</a> (<code>{payload.target_user_id}</code>)'
        ),
        TelegramMessage.render_html(
            t"操作管理员: <code>{payload.operator_name}</code>"
        ),
    ]
    if payload.server_name:
        lines.append(
            TelegramMessage.render_html(t"服务器: <code>{payload.server_name}</code>")
        )
    if payload.media_name:
        lines.append(
            TelegramMessage.render_html(t"媒体账号: <code>{payload.media_name}</code>")
        )
    if payload.warning_count is not None:
        lines.append(
            TelegramMessage.render_html(
                t"累计警告次数: <code>{payload.warning_count}</code>"
            )
        )
    if payload.cleared_messages:
        lines.append(
            TelegramMessage.render_html(
                t"尚未结算的发言: <code>{payload.cleared_messages}</code> 条，不再计入积分"
            )
        )

    show_score = (
        payload.economy.effective_points_warn
        if payload.action_type == "warn"
        else payload.economy.points_enabled
    )
    if show_score:
        if payload.score_delta is not None and payload.score_delta != 0:
            sign = "+" if payload.score_delta > 0 else ""
            lines.append(
                TelegramMessage.render_html(
                    t"积分变动: <code>{sign}{payload.score_delta}</code>"
                )
            )
        if payload.current_score is not None:
            lines.append(
                TelegramMessage.render_html(
                    t"当前积分余额: <code>{payload.current_score}</code>"
                )
            )

    if payload.economy.traffic_enabled:
        if payload.traffic_delta_bytes is not None and payload.traffic_delta_bytes != 0:
            sign = "+" if payload.traffic_delta_bytes > 0 else "-"
            lines.append(
                TelegramMessage.render_html(
                    t"当期流量临时调额: <code>{sign}{format_traffic_bytes(abs(payload.traffic_delta_bytes))}</code>"
                )
            )
        if payload.reset_cycle_usage:
            lines.append("当期已用流量: <code>已清零</code>")
        if payload.unsuspended_traffic:
            lines.append("超流状态: <code>已同步解除超流停用</code>")

    if payload.reason.strip():
        lines.append(
            TelegramMessage.render_html(
                t"操作说明: {_truncate_text(payload.reason, 240)}"
            )
        )

    detail_block = "\n".join(lines)
    footer = (
        "停用期间无法登录和播放，有效期照常计算。恢复需要由管理员操作。"
        if payload.action_type == "suspend"
        else ""
    )
    html_text = TelegramMessage.render_html(
        t"""\
        {emoji} <b>{header}</b>

        {detail_block:raw}

        {footer}""",
        collapse_blank_lines=True,
    )
    scope_suffix = (
        f"（{payload.server_name} / {payload.media_name}）"
        if payload.server_name and payload.media_name
        else ""
    )
    return _make_rendered(
        NotificationEvent.ADMIN_USER_ACTION,
        title=f"{header}{scope_suffix}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )


_SELF_ACTION_LABELS: dict[str, str] = {
    "register": "自助注册媒体账号回执",
    "renew": "账号续期成功回执",
    "reset_password": "重置密码安全回执",
    "redeem_code": "激活码核销回执",
    "other": "自助操作回执",
}


def _render_self_action_receipt(
    payload: SelfActionReceiptPayload,
) -> RenderedNotification:
    """渲染 SELF_ACTION_RECEIPT 自助操作脱敏回执（严禁渲染或落库明文密码与激活码）。"""
    header = _SELF_ACTION_LABELS.get(payload.action_type, "自助操作回执")
    lines: list[str] = []
    if payload.server_name:
        lines.append(
            TelegramMessage.render_html(t"服务器: <code>{payload.server_name}</code>")
        )
    if payload.media_name:
        lines.append(
            TelegramMessage.render_html(t"媒体账号: <code>{payload.media_name}</code>")
        )

    if payload.action_type == "reset_password":
        lines.append(
            "安全说明: <code>密码已重置（安全凭据仅当场展示，系统不留存明文密码）</code>"
        )
    elif payload.code_kind is not None:
        kind_label = "注册码" if payload.code_kind == "signup" else "续期码"
        lines.append(
            TelegramMessage.render_html(
                t"凭据核销: <code>已使用{kind_label}（已脱敏，系统不留存明文）</code>"
            )
        )

    if payload.expires_at is not None:
        lines.append(
            TelegramMessage.render_html(
                t"当前有效期至: <code>{format_local(payload.expires_at, '%Y-%m-%d %H:%M:%S')}</code>"
            )
        )
    if payload.cost_score > 0 and payload.economy.points_enabled:
        lines.append(
            TelegramMessage.render_html(t"消耗积分: <code>{payload.cost_score}</code>")
        )
    if payload.added_traffic_bytes > 0 and payload.economy.traffic_enabled:
        lines.append(
            TelegramMessage.render_html(
                t"新增当期流量: <code>+{format_traffic_bytes(payload.added_traffic_bytes)}</code>"
            )
        )
    if payload.auto_renew_enabled is not None and (
        payload.economy.effective_watch_time_renewal
        or payload.economy.effective_points_renew
    ):
        state_str = "已开启" if payload.auto_renew_enabled else "已关闭"
        lines.append(
            TelegramMessage.render_html(t"自动续期状态: <code>{state_str}</code>")
        )
    if payload.summary.strip():
        lines.append(
            TelegramMessage.render_html(t"摘要: {_truncate_text(payload.summary, 240)}")
        )

    body_block = "\n".join(lines) if lines else "操作已完成。"
    html_text = TelegramMessage.render_html(
        t"""\
        🧾 <b>{header}</b>

        {body_block:raw}""",
        collapse_blank_lines=True,
    )
    title_scope = (
        f"：{payload.server_name} / {payload.media_name}"
        if payload.server_name and payload.media_name
        else ""
    )
    return _make_rendered(
        NotificationEvent.SELF_ACTION_RECEIPT,
        title=f"{header}{title_scope}",
        telegram_html=html_text,
        action_url=payload.action_url or "miniapp.html?tab=accounts#accounts",
    )

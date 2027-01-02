"""运维告警、后台任务汇总与连通性测试卡片。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar, Literal

from core.telegram_message import TelegramMessage
from core.time_utils import format_local
from models.events import NotificationEvent
from models.radarr_webhook import (
    RadarrWebhookHealthPayload,
    RadarrWebhookManualInteractionPayload,
    RadarrWebhookTestPayload,
)
from models.sonarr_webhook import (
    SonarrWebhookHealthPayload,
    SonarrWebhookManualInteractionPayload,
    SonarrWebhookTestPayload,
)
from services.notification_renderer.base import (
    RenderedNotification,
    _format_bullet_preview,
    _format_expandable_quote,
    _join_card_sections,
    _make_rendered,
    _render_labeled_text_block,
    _render_ops_card,
    _safe_http_url,
    _truncate_text,
)
from services.notification_renderer.paths import file_name, hide_paths

_ARR_HEALTH_LEVEL_META: dict[str, tuple[str, str]] = {
    "error": ("🔴", "错误"),
    "warning": ("🟡", "警告"),
    "notice": ("🔵", "提示"),
    "ok": ("🟢", "正常"),
}


@dataclass(frozen=True, slots=True)
class ArrManualInteractionPayload:
    """Sonarr/Radarr 需要人工干预告警载荷（ARR_MANUAL_INTERACTION）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.ARR_MANUAL_INTERACTION

    server_name: str
    app_type: Literal["sonarr", "radarr", "arr"] = "arr"
    media_title: str = ""
    download_title: str = ""
    download_client: str = ""
    download_status: str = ""
    messages: Sequence[str] = ()
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: SonarrWebhookManualInteractionPayload
        | RadarrWebhookManualInteractionPayload,
        *,
        server_name: str = "",
    ) -> ArrManualInteractionPayload:
        """从 Sonarr/Radarr 人工干预 Webhook 载荷构造强类型告警载荷。"""
        is_sonarr = isinstance(payload, SonarrWebhookManualInteractionPayload)
        media_title = (
            (payload.series.title if payload.series else "")
            if is_sonarr
            else (payload.movie.title if payload.movie else "")
        )
        msgs: list[str] = []
        for item in payload.downloadStatusMessages:
            parts = [p for p in (item.title, "; ".join(item.messages)) if p]
            if parts:
                msgs.append("：".join(map(hide_paths, parts)))
        return cls(
            server_name=server_name
            or payload.instanceName
            or ("Sonarr" if is_sonarr else "Radarr"),
            app_type="sonarr" if is_sonarr else "radarr",
            media_title=media_title,
            download_title=hide_paths(payload.downloadInfo.title or ""),
            download_client=payload.downloadClient or "",
            download_status=payload.downloadStatus or "",
            messages=msgs,
        )


@dataclass(frozen=True, slots=True)
class ArrHealthIssuePayload:
    """Sonarr/Radarr 健康检查异常告警载荷（ARR_HEALTH_ISSUE）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.ARR_HEALTH_ISSUE

    server_name: str
    app_type: Literal["sonarr", "radarr", "arr"] = "arr"
    level: str = "warning"
    check_type: str = ""
    message: str = ""
    wiki_url: str | None = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: SonarrWebhookHealthPayload | RadarrWebhookHealthPayload,
        *,
        server_name: str = "",
    ) -> ArrHealthIssuePayload:
        """从 Sonarr/Radarr Health Webhook 构造告警载荷。"""
        is_sonarr = isinstance(payload, SonarrWebhookHealthPayload)
        return cls(
            server_name=server_name
            or payload.instanceName
            or ("Sonarr" if is_sonarr else "Radarr"),
            app_type="sonarr" if is_sonarr else "radarr",
            level=payload.level,
            check_type=payload.type,
            message=hide_paths(payload.message),
            wiki_url=payload.wikiUrl,
        )


@dataclass(frozen=True, slots=True)
class ArrHealthRestoredPayload:
    """Sonarr/Radarr 健康检查恢复通知载荷（ARR_HEALTH_RESTORED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.ARR_HEALTH_RESTORED

    server_name: str
    app_type: Literal["sonarr", "radarr", "arr"] = "arr"
    level: str = "ok"
    check_type: str = ""
    message: str = ""
    wiki_url: str | None = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: SonarrWebhookHealthPayload | RadarrWebhookHealthPayload,
        *,
        server_name: str = "",
    ) -> ArrHealthRestoredPayload:
        """从 Sonarr/Radarr HealthRestored Webhook 构造恢复载荷。"""
        is_sonarr = isinstance(payload, SonarrWebhookHealthPayload)
        return cls(
            server_name=server_name
            or payload.instanceName
            or ("Sonarr" if is_sonarr else "Radarr"),
            app_type="sonarr" if is_sonarr else "radarr",
            level=payload.level,
            check_type=payload.type,
            message=hide_paths(payload.message),
            wiki_url=payload.wikiUrl,
        )


@dataclass(frozen=True, slots=True)
class ArrTestPayload:
    """Sonarr/Radarr Webhook 测试事件载荷（ARR_TEST）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.ARR_TEST

    server_name: str
    app_type: Literal["sonarr", "radarr", "arr"] = "arr"
    instance_name: str = ""
    message: str = "Arr Webhook 测试连接成功"
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: SonarrWebhookTestPayload | RadarrWebhookTestPayload,
        *,
        server_name: str = "",
    ) -> ArrTestPayload:
        """从 Sonarr/Radarr Test Webhook 构造测试载荷。"""
        is_sonarr = isinstance(payload, SonarrWebhookTestPayload)
        return cls(
            server_name=server_name
            or payload.instanceName
            or ("Sonarr" if is_sonarr else "Radarr"),
            app_type="sonarr" if is_sonarr else "radarr",
            instance_name=payload.instanceName or "",
        )


@dataclass(frozen=True, slots=True)
class MediaAuthRiskPayload:
    """媒体服认证爆破或多次失败风控告警载荷（MEDIA_AUTH_RISK）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MEDIA_AUTH_RISK

    server_name: str
    username: str = ""
    client_name: str = ""
    device_name: str = ""
    remote_ip: str = ""
    failure_count: int = 1
    window_minutes: int = 5
    account_status: str = ""
    buttons: list[Any] | None = None
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class MediaUserLockedOutPayload:
    """媒体服账号登录锁定告警载荷（MEDIA_USER_LOCKED_OUT）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MEDIA_USER_LOCKED_OUT

    server_name: str
    media_user_name: str
    media_user_id: str = ""
    account_status: str = ""
    buttons: list[Any] | None = None
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class MediaTaskFailedPayload:
    """媒体服计划任务失败告警载荷（MEDIA_TASK_FAILED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MEDIA_TASK_FAILED

    server_name: str
    task_name: str
    task_state: str = "Failed"
    error_message: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class MediaSubtitleFailedPayload:
    """媒体服字幕自动下载失败告警载荷（MEDIA_SUBTITLE_FAILED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MEDIA_SUBTITLE_FAILED

    server_name: str
    item_name: str
    series_name: str | None = None
    item_type: str = ""
    language: str = ""
    error_message: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class MediaSystemTestPayload:
    """媒体服系统测试 Webhook 载荷（MEDIA_SYSTEM_TEST）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MEDIA_SYSTEM_TEST

    server_name: str
    server_type: str = "media"
    title: str = "媒体服 Webhook 测试通知"
    description: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class MkvProcessFailedPayload:
    """MKV 后台混流清理失败告警载荷（MKV_PROCESS_FAILED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MKV_PROCESS_FAILED

    file_path: str
    error_message: str
    server_name: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class MkvPathUnmappedPayload:
    """MKV 路径未映射跳过处理告警载荷（MKV_PATH_UNMAPPED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MKV_PATH_UNMAPPED

    server_name: str
    remote_path: str
    diagnostic: str
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class NfoProcessFailedPayload:
    """NFO 元数据生成失败告警载荷（NFO_PROCESS_FAILED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.NFO_PROCESS_FAILED

    target_path: str
    nfo_kind: str = "nfo"
    error_message: str = ""
    server_name: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class TranslatorErrorPayload:
    """AI 元数据翻译或媒体写回失败告警载荷（TRANSLATOR_ERROR）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.TRANSLATOR_ERROR

    server_name: str
    item_id: str = ""
    item_name: str = ""
    stage: str = "translate"
    error_message: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class QbShareLimitFailedPayload:
    """qBittorrent 做种分享率/时间限制设置失败告警载荷（QB_SHARE_LIMIT_FAILED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.QB_SHARE_LIMIT_FAILED

    server_name: str
    qb_server_name: str = ""
    download_id: str = ""
    error_message: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class ExternalServerErrorPayload:
    """外部媒体/Arr/qB 服务连接或 5xx 异常告警载荷（EXTERNAL_SERVER_ERROR）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.EXTERNAL_SERVER_ERROR

    server_name: str
    server_type: str
    operation: str = ""
    status_code: int | None = None
    error_message: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class ExternalServerRecoveredPayload:
    """外部服务异常恢复通知载荷（EXTERNAL_SERVER_RECOVERED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.EXTERNAL_SERVER_RECOVERED

    server_name: str
    server_type: str
    operation: str = ""
    detail: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class LifecycleRetryAlertPayload:
    """账号生命周期异步任务进入重试告警载荷（LIFECYCLE_RETRY_ALERT）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.LIFECYCLE_RETRY_ALERT

    server_name: str
    media_name: str
    user_id: int
    job_kind: str
    retry_count: int = 1
    error_message: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class NsfwRevokeRetryAlertPayload:
    """NSFW 权限撤销失败进入重试告警载荷（NSFW_REVOKE_RETRY_ALERT）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.NSFW_REVOKE_RETRY_ALERT

    server_name: str
    pending_count: int
    failed_count: int
    error_message: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class DbBackupFailedPayload:
    """数据库自动备份失败告警载荷（DB_BACKUP_FAILED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.DB_BACKUP_FAILED

    backup_path: str = ""
    error_message: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class CleanupInactiveSummaryPayload:
    """清理已退群用户的结果（CLEANUP_INACTIVE_SUMMARY）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.CLEANUP_INACTIVE_SUMMARY

    checked_count: int = 0
    cleaned_users: Sequence[str] = ()
    failed_users: Sequence[str] = ()
    # 首次出现的无法核实的用户；``unverified_count`` 还包含以前提示过的
    unverified_users: Sequence[str] = ()
    unverified_count: int = 0
    unverified_note: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class StartupCalibrationSummaryPayload:
    """启动恢复与生命周期校准非零变更摘要载荷（STARTUP_CALIBRATION_SUMMARY）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.STARTUP_CALIBRATION_SUMMARY

    total_accounts: int = 0
    backfilled_count: int = 0
    reset_count: int = 0
    banned_count: int = 0
    deleted_count: int = 0
    rescheduled_count: int = 0
    error_count: int = 0
    details: Sequence[str] = ()
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class OrphanSessionsSummaryPayload:
    """孤立挂起播放会话截断清理摘要载荷（ORPHAN_SESSIONS_SUMMARY）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.ORPHAN_SESSIONS_SUMMARY

    closed_count: int
    affected_servers: Sequence[str] = ()
    details: Sequence[str] = ()
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class UserPolicySyncSummaryPayload:
    """单服默认 UserPolicy 批量同步结果摘要载荷（USER_POLICY_SYNC_SUMMARY）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.USER_POLICY_SYNC_SUMMARY

    server_name: str
    total_count: int = 0
    updated_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    error_summary: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class SecurityLockSummaryPayload:
    """一键安全锁定执行结果摘要载荷（SECURITY_LOCK_SUMMARY）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SECURITY_LOCK_SUMMARY

    operator_name: str
    locked_count: int = 0
    pending_count: int = 0
    unmanaged_accounts: Sequence[str] = ()
    unchecked_servers: Sequence[str] = ()
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class TrashGuidesUpdatePayload:
    """TRaSH Guides 有更新、等待管理员确认的通知载荷（TRASH_GUIDES_UPDATE）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.TRASH_GUIDES_UPDATE

    # 每台服务器一行的说明
    servers: Sequence[str]
    published_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class TrashGuidesUnsupportedPayload:
    """新版 TRaSH Guides 无法识别的通知载荷（TRASH_GUIDES_UNSUPPORTED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.TRASH_GUIDES_UNSUPPORTED

    reason: str
    published_at: datetime
    # 正在使用的版本，从未成功下载过时为空
    current_published_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class TrashGuidesRecoveredPayload:
    """TRaSH Guides 恢复正常更新的通知载荷（TRASH_GUIDES_RECOVERED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.TRASH_GUIDES_RECOVERED

    published_at: datetime


@dataclass(frozen=True, slots=True)
class BatchTrafficReleaseSummaryPayload:
    """策略变更或周期核对批量解除超流停用运维摘要载荷（BATCH_TRAFFIC_RELEASE_SUMMARY）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.BATCH_TRAFFIC_RELEASE_SUMMARY

    server_name: str
    trigger_reason: str
    released_count: int
    skipped_banned_count: int = 0
    failed_count: int = 0
    released_accounts: Sequence[str] = ()
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class TelegramDeliveryDegradedPayload:
    """Telegram 投递重试耗尽或通道降级运维告警载荷（TELEGRAM_DELIVERY_DEGRADED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.TELEGRAM_DELIVERY_DEGRADED

    target_label: str
    event_type: str = ""
    failure_count: int = 1
    error_message: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class SystemTestPayload:
    """系统通知通路测试载荷（SYSTEM_TEST）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SYSTEM_TEST

    server_name: str = "系统全局"
    category: str = ""
    target_description: str = ""
    operator_name: str = ""
    triggered_at: datetime | None = None
    message: str = "这是一条系统通知通路测试消息。"
    action_url: str | None = None


def _render_arr_manual_interaction(
    payload: ArrManualInteractionPayload,
) -> RenderedNotification:
    """按 Notifiarr 紧凑运维卡片风格渲染 ARR_MANUAL_INTERACTION 告警。"""
    app_label = payload.app_type.upper()
    media_line = (
        TelegramMessage.render_html(t"🎬 <b>媒体</b>: <b>{payload.media_title}</b>")
        if payload.media_title
        else ""
    )
    meta_parts: list[str] = []
    if payload.download_client:
        meta_parts.append(
            TelegramMessage.render_html(
                t"⚙️ <b>下载器</b>: <code>{payload.download_client}</code>"
            )
        )
    if payload.download_status:
        meta_parts.append(
            TelegramMessage.render_html(
                t"📌 <b>状态</b>: <code>{payload.download_status}</code>"
            )
        )
    meta_line = " · ".join(meta_parts)
    task_block = _format_expandable_quote(
        payload.download_title, limit=180, prefix="📦 任务: "
    )
    msg_items = [
        TelegramMessage.render_html(t"• {_truncate_text(m, 160)}")
        for m in list(payload.messages)[:5]
        if str(m).strip()
    ]
    if len(payload.messages) > 5:
        msg_items.append(
            TelegramMessage.render_html(t"… 其余 {len(payload.messages) - 5} 条已省略")
        )
    detail_block = (
        f"<blockquote expandable>{'\n'.join(msg_items)}</blockquote>"
        if msg_items
        else ""
    )
    html_text = _join_card_sections(
        TelegramMessage.render_html(t"🛠️ <b>{app_label} 需要人工干预</b>"),
        [media_line, meta_line, task_block, detail_block],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #运维告警 #Arr"
        ),
    )
    return _make_rendered(
        NotificationEvent.ARR_MANUAL_INTERACTION,
        title=f"Arr 人工干预：{payload.server_name}",
        telegram_html=html_text,
        action_url=payload.action_url,
    )


def _render_arr_health_card(
    event: NotificationEvent,
    *,
    payload: ArrHealthIssuePayload | ArrHealthRestoredPayload,
    emoji: str,
    header: str,
) -> RenderedNotification:
    """按 Notifiarr 紧凑运维卡片风格共享渲染 Arr 健康检查异常或恢复通知。"""
    app_label = payload.app_type.upper()
    lvl_key = (payload.level or "").strip().lower()
    lvl_emoji, lvl_cn = _ARR_HEALTH_LEVEL_META.get(
        lvl_key, ("⚪", payload.level or "未知")
    )
    lvl_display = f"{lvl_emoji} {lvl_cn} ({payload.level})" if payload.level else lvl_cn

    meta_parts = [
        TelegramMessage.render_html(t"📊 <b>级别</b>: <code>{lvl_display}</code>")
    ]
    if payload.check_type:
        meta_parts.append(
            TelegramMessage.render_html(
                t"🔍 <b>检查项</b>: <code>{payload.check_type}</code>"
            )
        )
    meta_line = " · ".join(meta_parts)

    msg_block = _format_expandable_quote(payload.message, limit=360, prefix="📝 ")
    safe_wiki = _safe_http_url(payload.wiki_url)
    wiki_line = (
        TelegramMessage.render_html(
            t'🔗 <b>文档</b>: <a href="{safe_wiki}">Wiki 说明</a>'
        )
        if safe_wiki
        else ""
    )
    html_text = _join_card_sections(
        TelegramMessage.render_html(t"{emoji} <b>{app_label} {header}</b>"),
        [meta_line, msg_block, wiki_line],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #运维告警 #ArrHealth"
        ),
    )
    return _make_rendered(
        event,
        title=f"{header}：{payload.server_name} ({payload.check_type or payload.level})",
        telegram_html=html_text,
        action_url=payload.action_url,
    )


def _render_arr_health_issue(payload: ArrHealthIssuePayload) -> RenderedNotification:
    """渲染 ARR_HEALTH_ISSUE 告警。"""
    lvl_key = (payload.level or "").strip().lower()
    emoji = "🚨" if lvl_key == "error" else "🩺"
    return _render_arr_health_card(
        NotificationEvent.ARR_HEALTH_ISSUE,
        payload=payload,
        emoji=emoji,
        header="健康检查告警",
    )


def _render_arr_health_restored(
    payload: ArrHealthRestoredPayload,
) -> RenderedNotification:
    """渲染 ARR_HEALTH_RESTORED 恢复通知。"""
    return _render_arr_health_card(
        NotificationEvent.ARR_HEALTH_RESTORED,
        payload=payload,
        emoji="💚",
        header="健康检查已恢复",
    )


def _render_arr_test(payload: ArrTestPayload) -> RenderedNotification:
    """按 Notifiarr 紧凑运维卡片风格渲染 ARR_TEST Webhook 测试事件。"""
    app_label = payload.app_type.upper()
    inst_line = (
        TelegramMessage.render_html(
            t"🏷️ <b>实例</b>: <code>{payload.instance_name}</code>"
        )
        if payload.instance_name
        else ""
    )
    msg_block = _format_expandable_quote(payload.message, limit=200, prefix="📝 ")
    html_text = _join_card_sections(
        TelegramMessage.render_html(t"🧪 <b>{app_label} Webhook 测试通知</b>"),
        [inst_line, msg_block],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #运维测试 #Arr"
        ),
    )
    return _make_rendered(
        NotificationEvent.ARR_TEST,
        title=f"Arr 测试：{payload.server_name}",
        telegram_html=html_text,
        action_url=payload.action_url,
    )


# 登录失败的用户名、客户端与设备名由对方任意填写，过长会使告警超出 Telegram 的消息长度
_MAX_NAME_LENGTH = 64


def _render_account_status(status: str) -> str:
    if not status:
        return ""
    return TelegramMessage.render_html(t"📌 <b>账号情况</b>: {status}")


def _render_media_auth_risk(payload: MediaAuthRiskPayload) -> RenderedNotification:
    """按 Notifiarr 紧凑运维卡片风格渲染 MEDIA_AUTH_RISK 登录认证风险告警。"""
    user_display = _truncate_text(payload.username, _MAX_NAME_LENGTH) or "未知"
    fail_str = (
        f"{max(1, payload.failure_count)} 次 / {max(1, payload.window_minutes)} 分钟"
    )
    net_parts: list[str] = []
    if payload.remote_ip:
        net_parts.append(
            TelegramMessage.render_html(
                t"🌐 <b>IP</b>: <code>{_truncate_text(payload.remote_ip, _MAX_NAME_LENGTH)}</code>"
            )
        )
    if payload.client_name:
        net_parts.append(
            TelegramMessage.render_html(
                t"📱 <b>客户端</b>: <code>{_truncate_text(payload.client_name, _MAX_NAME_LENGTH)}</code>"
            )
        )
    if payload.device_name:
        net_parts.append(
            TelegramMessage.render_html(
                t"💻 <b>设备</b>: <code>{_truncate_text(payload.device_name, _MAX_NAME_LENGTH)}</code>"
            )
        )
    net_line = " · ".join(net_parts)
    html_text = _join_card_sections(
        "🔐 <b>媒体服登录异常风控告警</b>",
        [
            TelegramMessage.render_html(
                t"👤 <b>尝试账号</b>: <code>{user_display}</code> · ⚠️ <code>{fail_str}</code>"
            ),
            net_line,
            _render_account_status(payload.account_status),
        ],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #运维告警 #安全风控"
        ),
    )
    return _make_rendered(
        NotificationEvent.MEDIA_AUTH_RISK,
        title=f"认证风控告警：{payload.server_name}",
        telegram_html=html_text,
        buttons=payload.buttons,
        action_url=payload.action_url,
    )


def _render_media_user_locked_out(
    payload: MediaUserLockedOutPayload,
) -> RenderedNotification:
    """按 Notifiarr 紧凑运维卡片风格渲染 MEDIA_USER_LOCKED_OUT 媒体服用户锁定告警。"""
    id_part = (
        TelegramMessage.render_html(t" · 🆔 <code>{payload.media_user_id}</code>")
        if payload.media_user_id
        else ""
    )
    html_text = TelegramMessage.render_html(
        t"""\
        🔒 <b>媒体账号已被服务器锁定</b>

        👤 <b>媒体账号</b>: <code>{_truncate_text(payload.media_user_name, _MAX_NAME_LENGTH)}</code>{id_part:raw}
        {_render_account_status(payload.account_status):raw}

        🖥️ <code>{payload.server_name}</code> · #运维告警 #账号锁定""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.MEDIA_USER_LOCKED_OUT,
        title=f"账号锁定告警：{payload.server_name} / {payload.media_user_name}",
        telegram_html=html_text,
        buttons=payload.buttons,
        action_url=payload.action_url,
    )


def _render_media_task_failed(payload: MediaTaskFailedPayload) -> RenderedNotification:
    """按 Notifiarr 紧凑运维卡片风格渲染 MEDIA_TASK_FAILED 媒体服计划任务失败告警。"""
    state_part = (
        TelegramMessage.render_html(t" · 📊 <code>{payload.task_state}</code>")
        if payload.task_state
        else ""
    )
    err_block = _format_expandable_quote(payload.error_message, limit=360, prefix="📝 ")
    html_text = _join_card_sections(
        "⚠️ <b>媒体服计划任务执行失败</b>",
        [
            TelegramMessage.render_html(
                t"⚙️ <b>任务</b>: <code>{payload.task_name}</code>{state_part:raw}"
            ),
            err_block,
        ],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #运维告警 #媒体服任务"
        ),
    )
    return _make_rendered(
        NotificationEvent.MEDIA_TASK_FAILED,
        title=f"任务失败：{payload.server_name} / {payload.task_name}",
        telegram_html=html_text,
        action_url=payload.action_url,
    )


def _render_media_subtitle_failed(
    payload: MediaSubtitleFailedPayload,
) -> RenderedNotification:
    """按 Notifiarr 紧凑运维卡片风格渲染 MEDIA_SUBTITLE_FAILED 字幕下载失败告警。"""
    series_line = (
        TelegramMessage.render_html(t"📺 <b>剧集</b>: <b>{payload.series_name}</b>")
        if payload.series_name
        else ""
    )
    meta_parts: list[str] = []
    if payload.item_type:
        meta_parts.append(
            TelegramMessage.render_html(
                t"🏷️ <b>类型</b>: <code>{payload.item_type}</code>"
            )
        )
    if payload.language:
        meta_parts.append(
            TelegramMessage.render_html(
                t"🌐 <b>语言</b>: <code>{payload.language}</code>"
            )
        )
    meta_line = " · ".join(meta_parts)
    err_block = _format_expandable_quote(payload.error_message, limit=320, prefix="📝 ")
    html_text = _join_card_sections(
        "💬 <b>媒体字幕自动下载失败</b>",
        [
            series_line,
            TelegramMessage.render_html(t"🎬 <b>媒体</b>: <b>{payload.item_name}</b>"),
            meta_line,
            err_block,
        ],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #运维告警 #字幕"
        ),
    )
    return _make_rendered(
        NotificationEvent.MEDIA_SUBTITLE_FAILED,
        title=f"字幕下载失败：{payload.item_name}",
        telegram_html=html_text,
        action_url=payload.action_url,
    )


def _render_media_system_test(payload: MediaSystemTestPayload) -> RenderedNotification:
    """按 Notifiarr 紧凑运维卡片风格渲染 MEDIA_SYSTEM_TEST 媒体服 Webhook 测试通知。"""
    type_label = payload.server_type.capitalize() if payload.server_type else "媒体服"
    title_line = (
        TelegramMessage.render_html(t"📌 <b>标题</b>: <code>{payload.title}</code>")
        if payload.title
        else ""
    )
    desc_block = _format_expandable_quote(payload.description, limit=300, prefix="📝 ")
    html_text = _join_card_sections(
        TelegramMessage.render_html(t"🧪 <b>{type_label} Webhook 测试通知</b>"),
        [title_line, desc_block],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #运维测试 #媒体服"
        ),
    )
    return _make_rendered(
        NotificationEvent.MEDIA_SYSTEM_TEST,
        title=f"媒体服测试：{payload.server_name}",
        telegram_html=html_text,
        action_url=payload.action_url,
    )


_FULL_PATH_HINT = "ℹ️ 完整路径请查看程序日志"


def _render_mkv_process_failed(
    payload: MkvProcessFailedPayload,
) -> RenderedNotification:
    """渲染 MKV_PROCESS_FAILED 后台 MKV 处理失败告警。"""
    return _render_ops_card(
        NotificationEvent.MKV_PROCESS_FAILED,
        emoji="⚠️",
        header="MKV 自动清理失败（原文件保持完整）",
        title=f"MKV 处理失败：{_truncate_text(file_name(payload.file_path), 80)}",
        fields=[
            ("来源", payload.server_name),
            ("文件", _truncate_text(file_name(payload.file_path), 180)),
        ],
        blocks=[
            _render_labeled_text_block("诊断信息", hide_paths(payload.error_message)),
            _FULL_PATH_HINT,
        ],
        hashtag="#运维告警 #MKV",
        action_url=payload.action_url,
    )


def _render_mkv_path_unmapped(payload: MkvPathUnmappedPayload) -> RenderedNotification:
    """渲染 MKV_PATH_UNMAPPED 路径映射缺失跳过告警。"""
    return _render_ops_card(
        NotificationEvent.MKV_PATH_UNMAPPED,
        emoji="⚠️",
        header="MKV 处理跳过（路径未映射）",
        title=f"MKV 路径未映射：{payload.server_name}",
        fields=[
            ("来源", payload.server_name),
            ("文件", _truncate_text(file_name(payload.remote_path), 180)),
        ],
        blocks=[
            _render_labeled_text_block("诊断说明", hide_paths(payload.diagnostic)),
            _FULL_PATH_HINT,
        ],
        hashtag="#运维告警 #MKV",
        action_url=payload.action_url,
    )


def _render_nfo_process_failed(
    payload: NfoProcessFailedPayload,
) -> RenderedNotification:
    """渲染 NFO_PROCESS_FAILED NFO 元数据生成失败告警。"""
    # 每部剧集的文件都叫 tvshow.nfo，保留所在文件夹才能看出是哪一部
    target = (
        file_name(payload.target_path, parents=1)
        if payload.target_path.lower().endswith(".nfo")
        else hide_paths(payload.target_path)
    )
    return _render_ops_card(
        NotificationEvent.NFO_PROCESS_FAILED,
        emoji="📄",
        header="NFO 元数据生成失败",
        title=f"NFO 生成失败：{payload.nfo_kind}",
        fields=[
            ("来源", payload.server_name),
            ("NFO 类型", payload.nfo_kind),
            ("目标", _truncate_text(target, 180)),
        ],
        blocks=[
            _render_labeled_text_block("异常详情", hide_paths(payload.error_message)),
            _FULL_PATH_HINT,
        ],
        hashtag="#运维告警 #NFO",
        action_url=payload.action_url,
    )


def _render_translator_error(payload: TranslatorErrorPayload) -> RenderedNotification:
    """渲染 TRANSLATOR_ERROR AI 翻译/写回异常告警。"""
    return _render_ops_card(
        NotificationEvent.TRANSLATOR_ERROR,
        emoji="🤖",
        header="AI 元数据翻译异常",
        title=f"AI 翻译失败：{payload.server_name}",
        fields=[
            ("服务器", payload.server_name),
            ("媒体名称", payload.item_name),
            ("媒体 ID", payload.item_id),
            ("阶段", payload.stage),
        ],
        blocks=[_render_labeled_text_block("异常信息", payload.error_message)],
        hashtag="#运维告警 #Translator",
        action_url=payload.action_url,
    )


def _render_qb_share_limit_failed(
    payload: QbShareLimitFailedPayload,
) -> RenderedNotification:
    """渲染 QB_SHARE_LIMIT_FAILED 做种限制下发失败告警。"""
    return _render_ops_card(
        NotificationEvent.QB_SHARE_LIMIT_FAILED,
        emoji="🌱",
        header="qBittorrent 做种限制设置失败",
        title=f"qB 设种失败：{payload.qb_server_name or payload.server_name}",
        fields=[
            ("Arr 来源", payload.server_name),
            ("qB 实例", payload.qb_server_name),
            ("任务 Hash", payload.download_id),
        ],
        blocks=[_render_labeled_text_block("错误详情", payload.error_message)],
        hashtag="#运维告警 #qBittorrent",
        action_url=payload.action_url,
    )


def _render_external_server_error(
    payload: ExternalServerErrorPayload,
) -> RenderedNotification:
    """渲染 EXTERNAL_SERVER_ERROR 外部服务离线或 5xx 告警。"""
    return _render_ops_card(
        NotificationEvent.EXTERNAL_SERVER_ERROR,
        emoji="🔴",
        header="外部服务调用异常",
        title=f"外部服务异常：{payload.server_name}",
        fields=[
            ("服务器", payload.server_name),
            ("类型", payload.server_type),
            ("操作", payload.operation),
            ("HTTP 状态码", payload.status_code),
        ],
        blocks=[
            _render_labeled_text_block("错误详情", hide_paths(payload.error_message))
        ],
        hashtag="#运维告警 #服务异常",
        action_url=payload.action_url,
    )


def _render_external_server_recovered(
    payload: ExternalServerRecoveredPayload,
) -> RenderedNotification:
    """渲染 EXTERNAL_SERVER_RECOVERED 外部服务恢复通知。"""
    return _render_ops_card(
        NotificationEvent.EXTERNAL_SERVER_RECOVERED,
        emoji="🟢",
        header="外部服务已恢复正常",
        title=f"外部服务恢复：{payload.server_name}",
        fields=[
            ("服务器", payload.server_name),
            ("类型", payload.server_type),
            ("操作", payload.operation),
        ],
        blocks=[_render_labeled_text_block("恢复说明", payload.detail, limit=260)],
        hashtag="#运维恢复 #服务状态",
        action_url=payload.action_url,
    )


def _render_lifecycle_retry_alert(
    payload: LifecycleRetryAlertPayload,
) -> RenderedNotification:
    """渲染 LIFECYCLE_RETRY_ALERT 生命周期任务重试告警。"""
    return _render_ops_card(
        NotificationEvent.LIFECYCLE_RETRY_ALERT,
        emoji="🔁",
        header="账号生命周期任务进入重试",
        title=f"生命周期任务重试：{payload.server_name} / {payload.media_name}",
        fields=[
            ("服务器", payload.server_name),
            ("媒体账号", payload.media_name),
            ("Telegram ID", payload.user_id),
            ("任务类型", payload.job_kind),
            ("重试次数", payload.retry_count),
        ],
        blocks=[_render_labeled_text_block("错误详情", payload.error_message)],
        hashtag="#运维告警 #生命周期",
        action_url=payload.action_url,
    )


def _render_nsfw_revoke_retry_alert(
    payload: NsfwRevokeRetryAlertPayload,
) -> RenderedNotification:
    """渲染 NSFW_REVOKE_RETRY_ALERT NSFW 撤权失败重试告警。"""
    return _render_ops_card(
        NotificationEvent.NSFW_REVOKE_RETRY_ALERT,
        emoji="🔞",
        header="NSFW 权限撤销失败，已转入自动重试",
        title=f"NSFW 撤权重试：{payload.server_name}",
        fields=[
            ("服务器", payload.server_name),
            ("待撤权数", payload.pending_count),
            ("失败数", payload.failed_count),
        ],
        blocks=[_render_labeled_text_block("异常详情", payload.error_message)],
        hashtag="#运维告警 #NSFW",
        action_url=payload.action_url,
    )


def _render_db_backup_failed(payload: DbBackupFailedPayload) -> RenderedNotification:
    """渲染 DB_BACKUP_FAILED 数据库自动备份失败告警。"""
    return _render_ops_card(
        NotificationEvent.DB_BACKUP_FAILED,
        emoji="💾",
        header="数据库自动备份失败",
        title="数据库自动备份失败",
        fields=[("备份路径", _truncate_text(payload.backup_path, 180))],
        blocks=[_render_labeled_text_block("错误详情", payload.error_message)],
        hashtag="#运维告警 #数据库备份",
        action_url=payload.action_url,
    )


def _render_cleanup_inactive_summary(
    payload: CleanupInactiveSummaryPayload,
) -> RenderedNotification:
    """渲染 CLEANUP_INACTIVE_SUMMARY 已退群用户的清理结果。"""
    unverified = str(payload.unverified_count or "")
    if known := payload.unverified_count - len(payload.unverified_users):
        unverified += f"（其中 {known} 人以前提示过）"
    unverified_block = _format_bullet_preview(
        payload.unverified_users, label="无法核实，没有处理"
    )
    if unverified_block:
        hint = (
            f"按 ID 查不到这些人，且{payload.unverified_note}，不能确定是否已退群。"
            "可以在小程序「查找用户」中输入 ID 核对；同一个人不会重复提示。"
        )
        unverified_block += "\n" + TelegramMessage.render_html(t"{hint}")
    title = f"退群清理：已清理 {len(payload.cleaned_users)} 人"
    if payload.unverified_users:
        title += f"，{len(payload.unverified_users)} 人无法核实"
    return _render_ops_card(
        NotificationEvent.CLEANUP_INACTIVE_SUMMARY,
        emoji="🧹",
        header="已退群用户清理结果",
        title=title,
        fields=[
            ("检查人数", payload.checked_count),
            ("已清理", len(payload.cleaned_users)),
            ("清理失败", len(payload.failed_users)),
            ("无法核实", unverified),
        ],
        blocks=[
            _format_bullet_preview(payload.cleaned_users, label="已清理"),
            _format_bullet_preview(payload.failed_users, label="清理失败，下次重试"),
            unverified_block,
        ],
        hashtag="#运维摘要 #成员清理",
        action_url=payload.action_url,
    )


def _render_startup_calibration_summary(
    payload: StartupCalibrationSummaryPayload,
) -> RenderedNotification:
    """渲染 STARTUP_CALIBRATION_SUMMARY 启动校准非零变更摘要。"""
    detail_block = _format_bullet_preview(payload.details, label="校准明细")
    return _render_ops_card(
        NotificationEvent.STARTUP_CALIBRATION_SUMMARY,
        emoji="🧭",
        header="启动生命周期调度校准摘要",
        title=f"启动校准摘要：核验 {payload.total_accounts} 个账号",
        fields=[
            ("总核验账号", payload.total_accounts),
            ("补全删号时间", payload.backfilled_count),
            ("补跑账期重置", payload.reset_count),
            ("补跑过期封禁", payload.banned_count),
            ("补跑宽限删号", payload.deleted_count),
            ("重调度任务", payload.rescheduled_count),
            ("异常数", payload.error_count),
        ],
        blocks=[detail_block],
        hashtag="#运维摘要 #启动校准",
        action_url=payload.action_url,
    )


def _render_orphan_sessions_summary(
    payload: OrphanSessionsSummaryPayload,
) -> RenderedNotification:
    """渲染 ORPHAN_SESSIONS_SUMMARY 孤立挂起播放会话清理摘要。"""
    servers_str = ", ".join(s for s in payload.affected_servers if s.strip())
    detail_block = _format_bullet_preview(payload.details, label="截断明细")
    return _render_ops_card(
        NotificationEvent.ORPHAN_SESSIONS_SUMMARY,
        emoji="🎞️",
        header="孤立挂起播放会话清理摘要",
        title=f"孤立会话清理：截断 {payload.closed_count} 条",
        fields=[
            ("截断会话数", payload.closed_count),
            ("涉及服务器", servers_str),
        ],
        blocks=[detail_block],
        hashtag="#运维摘要 #会话清理",
        action_url=payload.action_url,
    )


def _render_user_policy_sync_summary(
    payload: UserPolicySyncSummaryPayload,
) -> RenderedNotification:
    """渲染 USER_POLICY_SYNC_SUMMARY 批量策略同步摘要。"""
    return _render_ops_card(
        NotificationEvent.USER_POLICY_SYNC_SUMMARY,
        emoji="🛡️",
        header="默认 UserPolicy 批量同步摘要",
        title=f"策略同步完成：{payload.server_name}",
        fields=[
            ("服务器", payload.server_name),
            ("处理总数", payload.total_count),
            ("成功同步", payload.updated_count),
            ("跳过数量", payload.skipped_count),
            ("失败数量", payload.failed_count),
        ],
        blocks=[
            _render_labeled_text_block("失败摘要", payload.error_summary, limit=300)
        ],
        hashtag="#运维摘要 #UserPolicy",
        action_url=payload.action_url,
    )


def _render_security_lock_summary(
    payload: SecurityLockSummaryPayload,
) -> RenderedNotification:
    """渲染 SECURITY_LOCK_SUMMARY 一键安全锁定执行摘要。"""
    return _render_ops_card(
        NotificationEvent.SECURITY_LOCK_SUMMARY,
        emoji="🔒",
        header="全部媒体账号已安全锁定",
        title="全部媒体账号已安全锁定",
        fields=[
            ("操作管理员", payload.operator_name),
            ("已停用账号", payload.locked_count),
            ("待自动重试", payload.pending_count),
            ("未受控账号", len(payload.unmanaged_accounts)),
        ],
        blocks=[
            _format_bullet_preview(
                payload.unmanaged_accounts,
                label="以下账号未绑定 Telegram 用户，未被停用，请到媒体服务器手动处理",
                max_items=20,
            ),
            _format_bullet_preview(
                payload.unchecked_servers, label="未能核对账号列表的服务器"
            ),
            "媒体服务器的 API Key 也可能已泄露，请重新生成并在系统设置中更新。",
        ],
        hashtag="#运维告警 #安全锁定",
        action_url=payload.action_url,
    )


def _render_trash_guides_update(
    payload: TrashGuidesUpdatePayload,
) -> RenderedNotification:
    """渲染 TRASH_GUIDES_UPDATE 推荐配置更新通知。"""
    return _render_ops_card(
        NotificationEvent.TRASH_GUIDES_UPDATE,
        emoji="🧭",
        header="TRaSH Guides 有更新",
        title="TRaSH Guides 有更新",
        fields=[
            (
                "指南版本",
                format_local(payload.published_at, "%Y-%m-%d")
                if payload.published_at
                else None,
            ),
        ],
        blocks=[
            _format_bullet_preview(payload.servers, label="待确认", max_items=20),
            "尚未写入任何改动。请打开小程序，在「系统设置 → 对应的服务器 → 管理 → TRaSH Guides 同步」中查看改动并确认。",
        ],
        hashtag="#TRaSHGuides",
    )


def _render_trash_guides_unsupported(
    payload: TrashGuidesUnsupportedPayload,
) -> RenderedNotification:
    """渲染 TRASH_GUIDES_UNSUPPORTED 新版指南无法识别通知。"""
    current = payload.current_published_at
    status = (
        "同步会继续使用当前版本，Sonarr / Radarr 的配置不受影响，但暂时收不到指南的后续更新。"
        if current
        else "目前没有可用的指南，暂时无法同步。"
    )
    return _render_ops_card(
        NotificationEvent.TRASH_GUIDES_UNSUPPORTED,
        emoji="⚠️",
        header="无法识别新版 TRaSH Guides",
        title="无法识别新版 TRaSH Guides",
        fields=[
            ("新版本", format_local(payload.published_at, "%Y-%m-%d")),
            ("当前使用", format_local(current, "%Y-%m-%d") if current else None),
            ("原因", payload.reason),
        ],
        blocks=[
            status,
            "请将 TellyMeta 更新到最新版本；如果已经是最新版本，请等待适配。恢复后会再通知您，其间不再重复提醒。",
        ],
        hashtag="#TRaSHGuides",
    )


def _render_trash_guides_recovered(
    payload: TrashGuidesRecoveredPayload,
) -> RenderedNotification:
    """渲染 TRASH_GUIDES_RECOVERED 指南恢复更新通知。"""
    return _render_ops_card(
        NotificationEvent.TRASH_GUIDES_RECOVERED,
        emoji="💚",
        header="TRaSH Guides 已恢复更新",
        title="TRaSH Guides 已恢复更新",
        fields=[("指南版本", format_local(payload.published_at, "%Y-%m-%d"))],
        blocks=["已能正常读取新版指南。如果您选择的内容有变化，会另外通知您确认。"],
        hashtag="#TRaSHGuides",
    )


def _render_batch_traffic_release_summary(
    payload: BatchTrafficReleaseSummaryPayload,
) -> RenderedNotification:
    """渲染 BATCH_TRAFFIC_RELEASE_SUMMARY 批量解除超流停用运维摘要。"""
    accounts_block = _format_bullet_preview(
        payload.released_accounts, label="已解除账号"
    )
    return _render_ops_card(
        NotificationEvent.BATCH_TRAFFIC_RELEASE_SUMMARY,
        emoji="📶",
        header="批量解除超流停用摘要",
        title=f"批量解除超流：{payload.server_name}（{payload.released_count} 个）",
        fields=[
            ("服务器", payload.server_name),
            ("触发原因", payload.trigger_reason),
            ("已解除停用", payload.released_count),
            ("保持过期封禁", payload.skipped_banned_count),
            ("失败数量", payload.failed_count),
        ],
        blocks=[accounts_block],
        hashtag="#运维摘要 #超流解除",
        action_url=payload.action_url,
    )


def _render_telegram_delivery_degraded(
    payload: TelegramDeliveryDegradedPayload,
) -> RenderedNotification:
    """渲染 TELEGRAM_DELIVERY_DEGRADED Telegram 投递降级告警。"""
    return _render_ops_card(
        NotificationEvent.TELEGRAM_DELIVERY_DEGRADED,
        emoji="📡",
        header="Telegram 通知投递降级告警",
        title=f"投递降级：{payload.target_label}",
        fields=[
            ("目标通道", payload.target_label),
            ("事件类型", payload.event_type),
            ("失败次数", payload.failure_count),
        ],
        blocks=[_render_labeled_text_block("最后错误", payload.error_message)],
        hashtag="#运维告警 #Telegram投递",
        action_url=payload.action_url,
    )


def _render_system_test(payload: SystemTestPayload) -> RenderedNotification:
    """渲染 SYSTEM_TEST 通路实测通知。"""
    category_line = (
        TelegramMessage.render_html(t"路由类别: <code>{payload.category}</code>")
        if payload.category
        else ""
    )
    target_line = (
        TelegramMessage.render_html(
            t"目标路由: <code>{payload.target_description}</code>"
        )
        if payload.target_description
        else ""
    )
    operator_line = (
        TelegramMessage.render_html(t"触发人: <code>{payload.operator_name}</code>")
        if payload.operator_name
        else ""
    )
    time_line = (
        TelegramMessage.render_html(
            t"测试时间: <code>{format_local(payload.triggered_at, '%Y-%m-%d %H:%M:%S')}</code>"
        )
        if payload.triggered_at is not None
        else ""
    )
    message_line = (
        TelegramMessage.render_html(t"测试说明: {_truncate_text(payload.message, 300)}")
        if payload.message
        else ""
    )
    html_text = TelegramMessage.render_html(
        t"""\
        🔔 <b>系统通知通路测试</b>

        来源: <code>{payload.server_name}</code>
        {category_line:raw}
        {target_line:raw}
        {operator_line:raw}
        {time_line:raw}
        {message_line:raw}

        #系统测试""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.SYSTEM_TEST,
        title=f"系统通知通路测试：{payload.server_name}",
        telegram_html=html_text,
        action_url=payload.action_url,
    )

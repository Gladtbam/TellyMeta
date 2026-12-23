"""求片提交、审批、完成与失败卡片。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

from telethon import Button

from core.telegram_message import TelegramMessage
from models.events import NotificationEvent
from services.notification_renderer.base import (
    EffectiveEconomyContext,
    RenderedNotification,
    _format_year_part,
    _make_rendered,
    _truncate_text,
)


@dataclass(frozen=True, slots=True)
class RequestSubmitPayload:
    """管理员求片审核卡片载荷（REQUEST_SUBMIT）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.REQUEST_SUBMIT

    server_name: str
    user_id: int
    user_name: str
    media_title: str
    library_name: str = ""
    media_year: int | str | None = None
    media_type: str = "TMDB"
    media_id: int | str = ""
    overview: str | None = None
    request_id: int | None = None
    reserved_cost: int = 0
    # 申请人与跟随者的总人数
    wanted_count: int = 1
    image: Any = None
    poster_url: str | None = None
    buttons: list[Any] | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class RequestApprovedPayload:
    """求片审核通过通知载荷（REQUEST_APPROVED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.REQUEST_APPROVED

    server_name: str
    media_title: str
    library_name: str | None = None
    media_year: int | str | None = None
    approver_name: str | None = None
    reserved_cost: int = 0
    request_id: int | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class RequestRejectedPayload:
    """求片审核拒绝通知载荷（REQUEST_REJECTED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.REQUEST_REJECTED

    server_name: str
    media_title: str
    library_name: str | None = None
    media_year: int | str | None = None
    reason: str = ""
    approver_name: str | None = None
    reserved_cost: int = 0
    request_id: int | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class RequestCompletedPayload:
    """求片真入库完结通知载荷（REQUEST_COMPLETED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.REQUEST_COMPLETED

    server_name: str
    media_title: str
    library_name: str | None = None
    media_year: int | str | None = None
    item_type: str | None = None
    reserved_cost: int = 0
    request_id: int | None = None
    # 收件人是点了“我也想看”的成员，而不是申请人
    is_follower: bool = False
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class RequestFollowClosedPayload:
    """跟随的求片未能入库通知载荷（REQUEST_FOLLOW_CLOSED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.REQUEST_FOLLOW_CLOSED

    server_name: str
    media_title: str
    library_name: str | None = None
    media_year: int | str | None = None
    reason: str = ""
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class RequestArrFailedPayload:
    """求片同步 Arr 失败通知载荷（REQUEST_ARR_FAILED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.REQUEST_ARR_FAILED

    server_name: str
    media_title: str
    library_name: str | None = None
    media_year: int | str | None = None
    fail_reason: str = ""
    approver_name: str | None = None
    reserved_cost: int = 0
    request_id: int | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class RequestExpiredPayload:
    """求片超时自动取消通知载荷（REQUEST_EXPIRED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.REQUEST_EXPIRED

    server_name: str
    media_title: str
    library_name: str | None = None
    media_year: int | str | None = None
    expire_days: int = 7
    reserved_cost: int = 0
    request_id: int | None = None
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


def _build_media_external_url(media_type: str, media_id: int | str) -> str | None:
    """按数据源类型与纯数字 ID 构造外部详情页直达链接（非纯数字 ID 返回 None 以防链接注入）。

    Args:
        media_type: 媒体数据源标识（如 ``"tvdb"``、``"tmdb"``）。
        media_id: 媒体条目的数字 ID。

    Returns:
        合法的外部详情页链接；不支持的类型或非纯数字 ID 返回 ``None``。
    """
    clean_id = str(media_id).strip()
    if not clean_id.isdigit():
        return None
    normalized_type = media_type.strip().lower()
    if normalized_type == "tvdb":
        return f"https://www.thetvdb.com/dereferrer/series/{clean_id}"
    if normalized_type == "tmdb":
        return f"https://www.themoviedb.org/movie/{clean_id}"
    return None


def _format_media_id_line(
    media_type: str,
    media_id: int | str | None,
    *,
    bold_label: bool = True,
    include_emoji: bool = True,
    label_suffix: str = "",
) -> str:
    """渲染媒体 ID 行：TVDB/TMDB 纯数字 ID 自动拼接可点击外链，其余回退为等宽代码展示。

    Args:
        media_type: 媒体数据源标识（如 ``"tvdb"``、``"tmdb"``）。
        media_id: 媒体 ID（为空或 ``None`` 时返回空串）。
        bold_label: 为 ``True`` 时使用 ``<b>`` 加粗标签。
        include_emoji: 为 ``True`` 时在行首添加 ``🔗 `` 图标。
        label_suffix: 标签后缀（如 ``" ID"``）。

    Returns:
        格式化后的 Telegram HTML 单行文本；无有效 ID 时返回空串。
    """
    if media_id is None:
        return ""
    clean_id = str(media_id).strip()
    if not clean_id:
        return ""
    label = f"{media_type.strip().upper()}{label_suffix}"
    prefix = "🔗 " if include_emoji else ""
    url = _build_media_external_url(media_type, clean_id)
    if url is not None:
        if bold_label:
            return TelegramMessage.render_html(
                t'{prefix}<b>{label}</b>: <a href="{url}">{clean_id}</a>'
            )
        return TelegramMessage.render_html(
            t'{prefix}{label}: <a href="{url}">{clean_id}</a>'
        )
    if bold_label:
        return TelegramMessage.render_html(
            t"{prefix}<b>{label}</b>: <code>{clean_id}</code>"
        )
    return TelegramMessage.render_html(t"{prefix}{label}: <code>{clean_id}</code>")


def _format_request_cost_line(
    label: str,
    reserved_cost: int,
    economy: EffectiveEconomyContext,
    *,
    prefix: str = "",
    bold_label: bool = False,
) -> str:
    """按 ADR-0004 条件格式化求片积分行；0 分免费或关闭积分求片时返回空串。

    Args:
        label: 纯文本积分标签（禁止拼入原始 HTML 标签，由内部模板统一加粗并转义）。
        reserved_cost: 预留/结算/退还的积分数额。
        economy: ADR-0004 有效经济开关快照。
        prefix: 可选前缀符号（如 ``"💰"``）。
        bold_label: 为 ``True`` 时使用 ``<b>`` 加粗标签文本。

    Returns:
        格式化后的 Telegram HTML 单行文本；不展示积分时返回空串。
    """
    if reserved_cost <= 0 or not economy.effective_points_request:
        return ""
    prefix_part = f"{prefix} " if prefix else ""
    if bold_label:
        return TelegramMessage.render_html(
            t"{prefix_part}<b>{label}</b>: <code>{reserved_cost}</code> 积分"
        )
    return TelegramMessage.render_html(
        t"{prefix_part}{label}: <code>{reserved_cost}</code> 积分"
    )


_REQUEST_TOPIC_STAGE_META: dict[str, tuple[str, str, str, str]] = {
    "approved": ("✅", "求片已批准", "已结算", "#已批准"),
    "rejected": ("❌", "求片已拒绝", "已退还", "#已拒绝"),
    "failed": ("❌", "求片添加失败", "已退还", "#添加失败"),
    "expired": ("⏰", "求片已超时自动取消", "已退还", "#已超时"),
    "canceled": ("🚫", "求片已由申请人撤销", "已退还", "#已撤销"),
    "completed": ("🎉", "求片已入库就绪", "已结算", "#已入库"),
}


def render_request_topic_card_status(
    *,
    stage: Literal[
        "approved", "rejected", "failed", "expired", "canceled", "completed"
    ],
    request_id: int,
    user_id: int,
    server_name: str,
    media_title: str,
    media_type: str,
    media_id: int | str,
    library_name: str | None = None,
    reserved_cost: int = 0,
    approver_name: str | None = None,
    detail_text: str | None = None,
    user_name: str | None = None,
    economy: EffectiveEconomyContext | None = None,
) -> str:
    """渲染求片状态终结/入库后回写原管理员审核卡片的 Telegram HTML 文本。

    Args:
        stage: 目标状态阶段（``approved`` / ``rejected`` / ``failed`` / ``expired`` / ``canceled`` / ``completed``）。
        request_id: 求片记录 ID。
        user_id: 申请人 Telegram 用户 ID。
        server_name: 目标媒体服务器名称。
        media_title: 媒体标题。
        media_type: 媒体外部标识类型（如 ``tmdb`` / ``tvdb``）。
        media_id: 媒体外部标识 ID。
        library_name: 可选目标媒体库名称。
        reserved_cost: 提交时预留积分数量。
        approver_name: 可选审核管理员名称。
        detail_text: 可选失败/拒绝/超时说明详情。
        user_name: 可选申请人展示名称（优先为 username），默认回退用户 ID 字符串。
        economy: 遵循 ADR-0004 的有效经济开关快照。

    Returns:
        已完成 HTML 转义并收敛多余空行的 Telegram HTML 字符串。
    """
    emoji, header, cost_label, tag = _REQUEST_TOPIC_STAGE_META[stage]
    effective_economy = economy or EffectiveEconomyContext()
    display_user = (user_name or "").strip() or str(user_id)
    library_line = (
        TelegramMessage.render_html(
            t"📂 <b>媒体库</b>: <code>{library_name.strip()}</code>"
        )
        if library_name and library_name.strip()
        else ""
    )
    id_line = _format_media_id_line(media_type, media_id)
    approver_line = (
        TelegramMessage.render_html(t"👮 <b>审核人</b>: <code>{approver_name}</code>")
        if approver_name and approver_name.strip()
        else ""
    )
    detail_line = (
        TelegramMessage.render_html(
            t"📝 <b>说明</b>: {_truncate_text(detail_text, 240)}"
        )
        if detail_text and detail_text.strip()
        else ""
    )
    cost_line = _format_request_cost_line(
        cost_label,
        max(0, int(reserved_cost)),
        effective_economy,
        prefix="💰",
        bold_label=True,
    )
    return TelegramMessage.render_html(
        t"""\
        {emoji} <b>{header}</b> (#{request_id})

        👤 <b>申请人</b>: <a href="tg://user?id={user_id}">{display_user}</a>
        🎬 <b>标题</b>: <b>{media_title}</b>
        🖥️ <b>服务器</b>: <code>{server_name}</code>
        {library_line:raw}
        {id_line:raw}
        {approver_line:raw}
        {detail_line:raw}
        {cost_line:raw}

        #求片 {tag}""",
        collapse_blank_lines=True,
    )


def _render_request_submit(payload: RequestSubmitPayload) -> RenderedNotification:
    """渲染 REQUEST_SUBMIT 审核卡片并按需自动构造批准/拒绝内联按钮。"""
    year_part = _format_year_part(payload.media_year)
    library_line = (
        TelegramMessage.render_html(
            t"📂 <b>媒体库</b>: <code>{payload.library_name.strip()}</code>"
        )
        if payload.library_name and payload.library_name.strip()
        else ""
    )
    overview_short = _truncate_text(payload.overview, 100)
    overview_line = (
        TelegramMessage.render_html(t"📝 <b>简介</b>: {overview_short}")
        if overview_short
        else ""
    )
    id_line = _format_media_id_line(payload.media_type, payload.media_id)
    wanted_line = (
        TelegramMessage.render_html(t"🙋 <b>想看</b>: <b>{payload.wanted_count}</b> 人")
        if payload.wanted_count > 1
        else ""
    )
    cost_line = _format_request_cost_line(
        "预留",
        payload.reserved_cost,
        payload.economy,
        prefix="💰",
        bold_label=True,
    )
    buttons = payload.buttons
    if buttons is None and payload.request_id is not None:
        buttons = [
            [
                Button.inline("✅ 批准", data=f"req_ap_{payload.request_id}".encode()),
                Button.inline(
                    "❌ 拒绝", data=f"req_deny_{payload.request_id}".encode()
                ),
            ]
        ]

    html_text = TelegramMessage.render_html(
        t"""\
        🎬 <b>收到新的求片请求</b>

        👤 <b>申请人</b>: <a href="tg://user?id={payload.user_id}">{payload.user_name}</a>
        {wanted_line:raw}
        🎬 <b>标题</b>: <b>{payload.media_title}</b>{year_part}
        🖥️ <b>服务器</b>: <code>{payload.server_name}</code>
        {library_line:raw}
        {overview_line:raw}
        {id_line:raw}
        {cost_line:raw}

        #求片 #待审核""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.REQUEST_SUBMIT,
        title=f"收到求片：{payload.media_title}{year_part}",
        telegram_html=html_text,
        buttons=buttons,
        image=payload.image if payload.image is not None else payload.poster_url,
        action_url=payload.action_url,
    )


def _render_request_dm_card(
    event: NotificationEvent,
    *,
    emoji: str,
    header: str,
    summary_title: str,
    media_title: str,
    media_year: int | str | None,
    server_name: str,
    library_name: str | None = None,
    approver_name: str | None = None,
    detail_label: str = "",
    detail_text: str = "",
    cost_label: str = "",
    reserved_cost: int = 0,
    economy: EffectiveEconomyContext,
    footer: str,
    request_id: int | None = None,
    action_url: str | None = None,
) -> RenderedNotification:
    """共享渲染求片状态变更私聊回执卡片（批准/拒绝/入库/失败/超时）。"""
    year_part = _format_year_part(media_year)
    library_line = (
        TelegramMessage.render_html(t"媒体库: <code>{library_name.strip()}</code>")
        if library_name and library_name.strip()
        else ""
    )
    approver_line = (
        TelegramMessage.render_html(t"审核人: <code>{approver_name}</code>")
        if approver_name
        else ""
    )
    detail_line = (
        TelegramMessage.render_html(
            t"<b>{detail_label}</b>: {_truncate_text(detail_text, 400)}"
        )
        if detail_label and detail_text.strip()
        else ""
    )
    cost_line = _format_request_cost_line(cost_label, reserved_cost, economy)
    html_text = TelegramMessage.render_html(
        t"""\
        {emoji} <b>{header}</b>

        片名: <b>{media_title}</b>{year_part}
        服务器: <code>{server_name}</code>
        {library_line:raw}
        {approver_line:raw}
        {detail_line:raw}
        {cost_line:raw}

        {footer}""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        event,
        title=f"{summary_title}：{media_title}{year_part}",
        telegram_html=html_text,
        action_url=action_url or "miniapp.html?tab=requests#requests",
    )


def _render_request_approved(payload: RequestApprovedPayload) -> RenderedNotification:
    """渲染 REQUEST_APPROVED 求片批准通知。"""
    return _render_request_dm_card(
        NotificationEvent.REQUEST_APPROVED,
        emoji="✅",
        header="求片已批准",
        summary_title="求片已批准",
        media_title=payload.media_title,
        media_year=payload.media_year,
        server_name=payload.server_name,
        library_name=payload.library_name,
        approver_name=payload.approver_name,
        cost_label="结算",
        reserved_cost=payload.reserved_cost,
        economy=payload.economy,
        footer="系统已自动将其加入下载队列，请耐心等待入库完成。",
        request_id=payload.request_id,
        action_url=payload.action_url,
    )


def _render_request_rejected(payload: RequestRejectedPayload) -> RenderedNotification:
    """渲染 REQUEST_REJECTED 求片拒绝通知。"""
    return _render_request_dm_card(
        NotificationEvent.REQUEST_REJECTED,
        emoji="❌",
        header="求片被拒绝",
        summary_title="求片被拒绝",
        media_title=payload.media_title,
        media_year=payload.media_year,
        server_name=payload.server_name,
        library_name=payload.library_name,
        approver_name=payload.approver_name,
        detail_label="拒绝原因",
        detail_text=payload.reason or "未通过审核",
        cost_label="已全额释放预留",
        reserved_cost=payload.reserved_cost,
        economy=payload.economy,
        footer="如有疑问，请联系管理员。",
        request_id=payload.request_id,
        action_url=payload.action_url,
    )


def _render_request_completed(payload: RequestCompletedPayload) -> RenderedNotification:
    """渲染 REQUEST_COMPLETED 求片真入库完成通知。"""
    type_detail = f"媒体类型: {payload.item_type}" if payload.item_type else ""
    return _render_request_dm_card(
        NotificationEvent.REQUEST_COMPLETED,
        emoji="🎉",
        header="想看的影片已入库" if payload.is_follower else "求片影片已入库",
        summary_title="想看的影片已入库" if payload.is_follower else "求片已入库",
        media_title=payload.media_title,
        media_year=payload.media_year,
        server_name=payload.server_name,
        library_name=payload.library_name,
        detail_label="详情" if type_detail else "",
        detail_text=type_detail,
        cost_label="已结算",
        reserved_cost=payload.reserved_cost,
        economy=payload.economy,
        footer=(
            "您标记想看的影片已可播放，祝您观影愉快！"
            if payload.is_follower
            else "所求影片已在目标媒体服务器就绪，祝您观影愉快！"
        ),
        request_id=payload.request_id,
        action_url=payload.action_url,
    )


def _render_request_follow_closed(
    payload: RequestFollowClosedPayload,
) -> RenderedNotification:
    """渲染 REQUEST_FOLLOW_CLOSED 跟随的求片未能入库通知。"""
    return _render_request_dm_card(
        NotificationEvent.REQUEST_FOLLOW_CLOSED,
        emoji="🙋",
        header="想看的影片暂不会入库",
        summary_title="想看的影片暂不会入库",
        media_title=payload.media_title,
        media_year=payload.media_year,
        server_name=payload.server_name,
        library_name=payload.library_name,
        detail_label="原因",
        detail_text=payload.reason,
        economy=payload.economy,
        footer="如仍想看，可以在小程序中自己提交求片。",
        action_url=payload.action_url,
    )


def _render_request_arr_failed(
    payload: RequestArrFailedPayload,
) -> RenderedNotification:
    """渲染 REQUEST_ARR_FAILED 求片提交 Arr 失败通知。"""
    return _render_request_dm_card(
        NotificationEvent.REQUEST_ARR_FAILED,
        emoji="❌",
        header="求片添加失败",
        summary_title="求片添加失败",
        media_title=payload.media_title,
        media_year=payload.media_year,
        server_name=payload.server_name,
        library_name=payload.library_name,
        approver_name=payload.approver_name,
        detail_label="失败原因",
        detail_text=payload.fail_reason or "外部媒体下载服务调用失败",
        cost_label="已全额释放预留",
        reserved_cost=payload.reserved_cost,
        economy=payload.economy,
        footer="您可稍后重试提交或联系管理员排查 Arr 实例状态。",
        request_id=payload.request_id,
        action_url=payload.action_url,
    )


def _render_request_expired(payload: RequestExpiredPayload) -> RenderedNotification:
    """渲染 REQUEST_EXPIRED 求片超时自动取消通知。"""
    return _render_request_dm_card(
        NotificationEvent.REQUEST_EXPIRED,
        emoji="⏰",
        header="求片已超时自动取消",
        summary_title="求片超时取消",
        media_title=payload.media_title,
        media_year=payload.media_year,
        server_name=payload.server_name,
        library_name=payload.library_name,
        detail_label="说明",
        detail_text=f"待审核已满 {max(1, int(payload.expire_days))} 天未处理，系统已自动取消",
        cost_label="已全额释放预留",
        reserved_cost=payload.reserved_cost,
        economy=payload.economy,
        footer="如需继续求片可重新发起申请。",
        request_id=payload.request_id,
        action_url=payload.action_url,
    )

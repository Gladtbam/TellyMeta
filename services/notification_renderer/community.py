"""社区积分结算与入群/退群审计卡片。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, ClassVar, Literal

from core.telegram_message import TelegramMessage
from core.time_utils import format_local, to_local
from models.events import NotificationEvent
from services.notification_renderer.base import (
    EffectiveEconomyContext,
    RenderedNotification,
    _format_duration_seconds,
    _make_rendered,
    _truncate_text,
)


@dataclass(frozen=True, slots=True)
class ScoreLeaderboardEntry:
    """积分结算榜单条目结构。"""

    user_id: int
    user_name: str
    score: int


@dataclass(frozen=True, slots=True)
class ScoreSettlementReportPayload:
    """社区活跃积分结算榜单播报载荷（SCORE_SETTLEMENT_REPORT）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SCORE_SETTLEMENT_REPORT

    total_score_settled: int = 0
    daily_top: Sequence[ScoreLeaderboardEntry] = ()
    overall_top: Sequence[ScoreLeaderboardEntry] = ()
    is_manual: bool = False
    economy: EffectiveEconomyContext = field(default_factory=EffectiveEconomyContext)
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class WatchTimeLeaderboardEntry:
    """观看时长榜条目。"""

    rank: int
    user_id: int
    user_name: str
    watch_seconds: int


@dataclass(frozen=True, slots=True)
class WatchTimeLeaderboardPayload:
    """观看时长榜载荷（WATCH_TIME_LEADERBOARD），日期范围包含首尾两天。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.WATCH_TIME_LEADERBOARD

    start: date
    end: date
    entries: Sequence[WatchTimeLeaderboardEntry]
    participant_count: int
    buttons: list[Any] | None = None


@dataclass(frozen=True, slots=True)
class ServiceAnnouncementPayload:
    """维护公告载荷（SERVICE_ANNOUNCEMENT）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SERVICE_ANNOUNCEMENT

    text: str
    ends_at: datetime | None = None
    # 公告已结束，``text`` 为原公告内容
    is_finished: bool = False


@dataclass(frozen=True, slots=True)
class VerificationRejectAuditPayload:
    """入群验证超时或管理员拒审踢封审计载荷（VERIFICATION_REJECT_AUDIT）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.VERIFICATION_REJECT_AUDIT

    user_id: int
    user_name: str = ""
    action: Literal["kicked", "banned", "declined"] = "kicked"
    reason: str = "入群验证超时或未通过"
    cleaned_accounts_summary: str = ""
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class VerificationRejectSummaryPayload:
    """短时间内多次入群验证未通过的汇总载荷（VERIFICATION_REJECT_AUDIT）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.VERIFICATION_REJECT_AUDIT

    rejections: Sequence[VerificationRejectAuditPayload]


@dataclass(frozen=True, slots=True)
class VerificationHelpPayload:
    """无法完成入群验证，请管理员处理（VERIFICATION_HELP）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.VERIFICATION_HELP

    user_id: int
    user_name: str
    is_join_request: bool
    wait_hours: int
    buttons: list[Any] | None = None


@dataclass(frozen=True, slots=True)
class SuspiciousBehaviorPayload:
    """成员疑似使用脚本自动操作（SUSPICIOUS_BEHAVIOR）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SUSPICIOUS_BEHAVIOR

    user_id: int
    user_name: str
    detail: str
    buttons: list[Any] | None = None


@dataclass(frozen=True, slots=True)
class SharedDevicePerson:
    """登录过同一台设备的人。"""

    user_id: int
    name: str
    # 每个媒体账号一项，格式为“服务器 / 用户名”，停用的会注明
    accounts: tuple[str, ...] = ()
    # 关闭积分时为空
    score: int | None = None
    joined_at: datetime | None = None
    is_newest: bool = False
    # 在群里的状态，正常时为空
    status: str = ""
    # 在小程序中打开用户卡片的链接
    card_url: str = ""


@dataclass(frozen=True, slots=True)
class SharedDevicePayload:
    """不同的人在同一台设备上登录过媒体账号（SHARED_DEVICE）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SHARED_DEVICE

    people: tuple[SharedDevicePerson, ...]
    device_label: str = ""
    has_banned: bool = False
    # 人数已达上限，今后不再用这台设备判断
    is_last: bool = False
    buttons: list[Any] | None = None


@dataclass(frozen=True, slots=True)
class MemberLeftCleanupAuditPayload:
    """群成员退群自动清理联动审计载荷（MEMBER_LEFT_CLEANUP_AUDIT）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MEMBER_LEFT_CLEANUP_AUDIT

    user_id: int
    user_name: str = ""
    cleaned_servers: Sequence[str] = ()
    success: bool = True
    detail: str = ""
    action_url: str | None = None


def _format_ranking_html(rows: Iterable[tuple[int, int, str, int | str]]) -> str:
    """安全渲染榜单，每行依次为名次、用户 ID、昵称与数值。"""
    lines: list[str] = []
    for rank, user_id, user_name, value in rows:
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, f"{rank}.")
        display_name = user_name or str(user_id)
        lines.append(
            TelegramMessage.render_html(
                t'{medal} <a href="tg://user?id={user_id}">{display_name}</a> — <code>{value}</code>'
            )
        )
    return "\n".join(lines)


def _format_leaderboard_html(entries: Sequence[ScoreLeaderboardEntry]) -> str:
    """安全渲染积分排行榜条目列表。"""
    return _format_ranking_html(
        (rank, entry.user_id, entry.user_name, entry.score)
        for rank, entry in enumerate(entries[:10], 1)
    )


def _render_score_settlement_report(
    payload: ScoreSettlementReportPayload,
) -> RenderedNotification:
    """渲染 SCORE_SETTLEMENT_REPORT 社区活跃积分结算榜单播报。"""
    mode_tag = "手动结算" if payload.is_manual else "每日定时结算"
    if payload.total_score_settled <= 0 and not payload.daily_top:
        html_text = TelegramMessage.render_html(
            t"""\
            📊 <b>每日积分结算报告</b>（{mode_tag}）

            今日无活跃积分变动。""",
            collapse_blank_lines=True,
        )
        return _make_rendered(
            NotificationEvent.SCORE_SETTLEMENT_REPORT,
            title="每日积分结算报告：今日无活跃积分变动",
            telegram_html=html_text,
            action_url=payload.action_url,
        )

    daily_block = (
        f"📈 <b>今日积分飙升榜 (Top 10)</b>\n{_format_leaderboard_html(payload.daily_top)}"
        if payload.daily_top
        else ""
    )
    overall_block = (
        f"🏆 <b>积分总榜 (Top 10)</b>\n{_format_leaderboard_html(payload.overall_top)}"
        if payload.overall_top
        else ""
    )
    html_text = TelegramMessage.render_html(
        t"""\
        📊 <b>每日积分结算报告</b>（{mode_tag}）

        本次共结算 <b>{payload.total_score_settled}</b> 活跃度积分。

        {daily_block:raw}

        {overall_block:raw}""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.SCORE_SETTLEMENT_REPORT,
        title=f"每日积分结算报告：共结算 {payload.total_score_settled} 积分",
        telegram_html=html_text,
        action_url=payload.action_url,
    )


def _render_watch_time_leaderboard(
    payload: WatchTimeLeaderboardPayload,
) -> RenderedNotification:
    """渲染 WATCH_TIME_LEADERBOARD 观看时长榜。"""
    period = f"{payload.start:%m-%d} 至 {payload.end:%m-%d}"
    ranking = _format_ranking_html(
        (
            entry.rank,
            entry.user_id,
            entry.user_name,
            _format_duration_seconds(entry.watch_seconds),
        )
        for entry in payload.entries
    )
    html_text = TelegramMessage.render_html(
        t"""\
        🎬 <b>一周观看时长榜</b>（{period}）

        {ranking:raw}

        共 <b>{payload.participant_count}</b> 人上榜。""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.WATCH_TIME_LEADERBOARD,
        title=f"一周观看时长榜（{period}）",
        telegram_html=html_text,
        buttons=payload.buttons,
    )


def _render_service_announcement(
    payload: ServiceAnnouncementPayload,
) -> RenderedNotification:
    """渲染 SERVICE_ANNOUNCEMENT 维护公告。"""
    header = "✅ <b>维护已结束</b>" if payload.is_finished else "📢 <b>公告</b>"
    ends_line = (
        TelegramMessage.render_html(
            t"预计结束: <code>{to_local(payload.ends_at):%m-%d %H:%M}</code>"
        )
        if payload.ends_at is not None and not payload.is_finished
        else ""
    )
    body = (
        TelegramMessage.render_html(t"<blockquote>{payload.text}</blockquote>")
        if payload.is_finished
        else TelegramMessage.render_html(t"{payload.text}")
    )
    return _make_rendered(
        NotificationEvent.SERVICE_ANNOUNCEMENT,
        title="维护已结束" if payload.is_finished else "公告",
        telegram_html="\n\n".join(part for part in (header, body, ends_line) if part),
    )


_REJECT_ACTION_LABELS = {
    "kicked": "踢出群组",
    "banned": "封禁移出",
    "declined": "拒绝入群申请",
}
# 汇总中最多列出的成员数；清理了媒体账号的成员较重要，单独列出更多
_SUMMARY_MEMBERS = 10
_SUMMARY_CLEANED_MEMBERS = 20


def _render_verification_reject_summary(
    payload: VerificationRejectSummaryPayload,
) -> RenderedNotification:
    """渲染短时间内多次入群验证未通过的汇总。"""

    def mention(item: VerificationRejectAuditPayload) -> str:
        name = _truncate_text(item.user_name or str(item.user_id), 32)
        return TelegramMessage.render_html(
            t'<a href="tg://user?id={item.user_id}">{name}</a>'
        )

    def more(total: int, shown: int) -> str:
        return f"，另有 {total - shown} 人" if total > shown else ""

    # 同一账号可能反复申请，按最近一次列出
    members = {item.user_id: item for item in payload.rejections}
    cleaned = [
        item for item in payload.rejections if item.cleaned_accounts_summary.strip()
    ]
    reasons = Counter(item.reason for item in payload.rejections)
    lines = [
        "🛡️ <b>入群验证未通过汇总</b>",
        "",
        TelegramMessage.render_html(
            t"上次通知后共 <b>{len(payload.rejections)}</b> 次，涉及 {len(members)} 人"
        ),
        *(
            TelegramMessage.render_html(t"• {reason}: <code>{count}</code>")
            for reason, count in reasons.most_common()
        ),
        "",
        "用户: "
        + "、".join(mention(item) for item in list(members.values())[:_SUMMARY_MEMBERS])
        + more(len(members), _SUMMARY_MEMBERS),
    ]
    if cleaned:
        lines += ["", "<b>已清理媒体账号</b>"]
        for item in cleaned[:_SUMMARY_CLEANED_MEMBERS]:
            detail = TelegramMessage.render_html(
                t"{_truncate_text(item.cleaned_accounts_summary, 80)}"
            )
            lines.append(f"• {mention(item)}: {detail}")
        if hidden := more(len(cleaned), _SUMMARY_CLEANED_MEMBERS):
            lines.append(hidden.removeprefix("，"))
    lines += ["", "#社区治理 #入群验证"]
    return _make_rendered(
        NotificationEvent.VERIFICATION_REJECT_AUDIT,
        title=f"入群验证未通过汇总：{len(payload.rejections)} 次",
        telegram_html="\n".join(lines),
    )


def _render_verification_reject_audit(
    payload: VerificationRejectAuditPayload | VerificationRejectSummaryPayload,
) -> RenderedNotification:
    """渲染 VERIFICATION_REJECT_AUDIT 入群验证拒审/超时踢封审计。"""
    if isinstance(payload, VerificationRejectSummaryPayload):
        return _render_verification_reject_summary(payload)
    action_label = _REJECT_ACTION_LABELS[payload.action]
    display_name = payload.user_name or str(payload.user_id)
    cleaned_line = (
        TelegramMessage.render_html(
            t"关联账号清理: {_truncate_text(payload.cleaned_accounts_summary, 200)}"
        )
        if payload.cleaned_accounts_summary.strip()
        else ""
    )
    html_text = TelegramMessage.render_html(
        t"""\
        🛡️ <b>入群验证未通过清理审计</b>

        目标用户: <a href="tg://user?id={payload.user_id}">{display_name}</a> (<code>{payload.user_id}</code>)
        执行动作: <code>{action_label}</code>
        原因: <code>{payload.reason}</code>
        {cleaned_line:raw}

        #社区治理 #入群验证""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.VERIFICATION_REJECT_AUDIT,
        title=f"入群验证清理审计：{display_name} ({action_label})",
        telegram_html=html_text,
        action_url=payload.action_url,
    )


def _render_verification_help(payload: VerificationHelpPayload) -> RenderedNotification:
    """渲染 VERIFICATION_HELP 入群验证求助。"""
    state = "正在申请入群" if payload.is_join_request else "已在群内，暂时不能发言"
    html_text = TelegramMessage.render_html(t"""\
        🙋 <b>有人无法完成入群验证</b>

        <a href="tg://user?id={payload.user_id}">{payload.user_name}</a> (<code>{payload.user_id}</code>)
        {state}，请您决定是否通过。

        脚本也可以发出这样的请求，请先看一下对方的资料。{payload.wait_hours} 小时内没有处理，将视为不通过。

        #社区治理 #入群验证""")
    return _make_rendered(
        NotificationEvent.VERIFICATION_HELP,
        title=f"入群验证求助：{payload.user_name}",
        telegram_html=html_text,
        buttons=payload.buttons,
    )


def _render_suspicious_behavior(
    payload: SuspiciousBehaviorPayload,
) -> RenderedNotification:
    """渲染 SUSPICIOUS_BEHAVIOR 疑似自动操作的提醒。"""
    html_text = TelegramMessage.render_html(t"""\
        🤖 <b>疑似自动操作</b>

        <a href="tg://user?id={payload.user_id}">{payload.user_name}</a> (<code>{payload.user_id}</code>)
        {payload.detail}

        也可能只是手快，或使用了 Telegram 的定时发送。没有做任何处理，请您判断。

        #社区治理 #可疑行为""")
    return _make_rendered(
        NotificationEvent.SUSPICIOUS_BEHAVIOR,
        title=f"疑似自动操作：{payload.user_name}",
        telegram_html=html_text,
        buttons=payload.buttons,
    )


def _describe_shared_device_person(index: int, person: SharedDevicePerson) -> str:
    notes = "".join(
        f"【{note}】"
        for note in (person.status, "较晚入群" if person.is_newest else "")
        if note
    )
    joined = (
        format_local(person.joined_at, "%Y-%m-%d %H:%M") if person.joined_at else "未知"
    )
    details = [f"入群: {joined}"]
    if person.score is not None:
        details.append(f"积分: {person.score}")
    accounts = "、".join(person.accounts) or "无"
    if person.card_url:
        details.append(
            TelegramMessage.render_html(t'<a href="{person.card_url}">用户卡片</a>')
        )
    return TelegramMessage.render_html(t"""\
        {index}. <a href="tg://user?id={person.user_id}">{person.name}</a> (<code>{person.user_id}</code>){notes}
        {" · ".join(details):raw}
        媒体账号: {accounts}""")


def _render_shared_device(payload: SharedDevicePayload) -> RenderedNotification:
    """渲染 SHARED_DEVICE 疑似大小号的提醒。"""
    title = "被封的人可能换号回来了" if payload.has_banned else "疑似大小号"
    icon = "🚨" if payload.has_banned else "👥"
    people = "\n\n".join(
        _describe_shared_device_person(index, person)
        for index, person in enumerate(payload.people, 1)
    )
    device = (
        TelegramMessage.render_html(t"设备: <code>{payload.device_label}</code>")
        if payload.device_label
        else ""
    )
    last_note = (
        "登录过这台设备的人太多，更像是播放器给所有人用了相同的设备号，以后不再用它判断。"
        if payload.is_last
        else ""
    )
    html_text = TelegramMessage.render_html(
        t"""\
        {icon} <b>{title}</b>

        下面的人在同一台设备上用过各自的媒体账号。
        {device:raw}

        {people:raw}

        也可能是家人共用电视，或在朋友家登录过。没有做任何处理，请您判断。
        {last_note}

        「停用」只停用媒体账号；「移出」会移出群组、禁止再次加入，并停用媒体账号。两者都不会删除数据。

        #社区治理 #大小号""",
        collapse_blank_lines=True,
    )
    names = "、".join(person.name for person in payload.people)
    return _make_rendered(
        NotificationEvent.SHARED_DEVICE,
        title=f"{title}：{names}",
        telegram_html=html_text,
        buttons=payload.buttons,
    )


def _render_member_left_cleanup_audit(
    payload: MemberLeftCleanupAuditPayload,
) -> RenderedNotification:
    """渲染 MEMBER_LEFT_CLEANUP_AUDIT 群成员退群联动清理审计。"""
    display_name = payload.user_name or str(payload.user_id)
    servers_str = ", ".join(s for s in payload.cleaned_servers if s.strip())
    servers_line = (
        TelegramMessage.render_html(t"已清理媒体服: <code>{servers_str}</code>")
        if servers_str
        else "已清理媒体服: <code>无绑定媒体账号</code>"
    )
    status_label = "清理完成" if payload.success else "部分失败待重试"
    detail_line = (
        TelegramMessage.render_html(t"详情: {_truncate_text(payload.detail, 240)}")
        if payload.detail.strip()
        else ""
    )
    html_text = TelegramMessage.render_html(
        t"""\
        👋 <b>群成员退群自动清理审计</b>

        退群用户: <a href="tg://user?id={payload.user_id}">{display_name}</a> (<code>{payload.user_id}</code>)
        清理状态: <code>{status_label}</code>
        {servers_line:raw}
        {detail_line:raw}

        #社区治理 #退群清理""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        NotificationEvent.MEMBER_LEFT_CLEANUP_AUDIT,
        title=f"退群清理审计：{display_name} ({status_label})",
        telegram_html=html_text,
        action_url=payload.action_url,
    )

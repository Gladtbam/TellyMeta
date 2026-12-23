"""片源报错：管理员处理卡片与处理结果通知。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from telethon import Button

from core.telegram_message import TelegramMessage
from models.events import NotificationEvent
from services.notification_renderer.base import (
    RenderedNotification,
    _join_card_sections,
    _make_rendered,
    _render_labeled_text_block,
)

_KIND_LABELS = {
    "subtitle": "字幕缺失或错误",
    "av_sync": "音画不同步",
    "video": "画面异常",
    "audio": "声音异常",
    "missing": "缺集或无法播放",
    "other": "其他问题",
}


@dataclass(frozen=True, slots=True)
class MediaIssueSubmitPayload:
    """片源报错提交载荷（MEDIA_ISSUE_SUBMIT），按钮供管理员直接处理。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MEDIA_ISSUE_SUBMIT

    issue_id: int
    server_name: str
    user_id: int
    user_name: str
    kind: str
    media_title: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class MediaIssueHandledPayload:
    """片源报错处理结果载荷（MEDIA_ISSUE_HANDLED），私聊告知提交者。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MEDIA_ISSUE_HANDLED

    server_name: str
    kind: str
    media_title: str
    is_resolved: bool
    reply: str = ""
    action_url: str | None = "miniapp.html?tab=issues"


def _issue_lines(payload: MediaIssueSubmitPayload) -> list[str]:
    return [
        TelegramMessage.render_html(t"🎬 <b>影片</b>: {payload.media_title}"),
        TelegramMessage.render_html(t"⚠️ <b>问题</b>: {_KIND_LABELS[payload.kind]}"),
        TelegramMessage.render_html(t"🖥️ <b>服务器</b>: {payload.server_name}"),
        TelegramMessage.render_html(
            t'👤 <b>提交人</b>: <a href="tg://user?id={payload.user_id}">{payload.user_name}</a>'
        ),
        _render_labeled_text_block("📝 说明", payload.detail, limit=500),
    ]


def _render_media_issue_submit(
    payload: MediaIssueSubmitPayload,
) -> RenderedNotification:
    """渲染 MEDIA_ISSUE_SUBMIT 待处理卡片。"""
    header = TelegramMessage.render_html(
        t"🛠️ <b>片源报错</b> <code>#{payload.issue_id}</code>"
    )
    return _make_rendered(
        NotificationEvent.MEDIA_ISSUE_SUBMIT,
        title=f"片源报错：{payload.media_title}",
        telegram_html=_join_card_sections(
            header, _issue_lines(payload), "需要附上回复时，请在小程序中处理。"
        ),
        buttons=[
            [
                Button.inline("✅ 已修复", f"issue_ok_{payload.issue_id}"),
                Button.inline("🚫 不处理", f"issue_no_{payload.issue_id}"),
            ]
        ],
    )


def render_handled_issue_card(
    payload: MediaIssueSubmitPayload,
    *,
    is_resolved: bool,
    handler_name: str,
    reply: str,
) -> str:
    """渲染已处理的报错卡片，用于替换原待处理卡片。"""
    header = TelegramMessage.render_html(
        t"{'✅' if is_resolved else '🚫'} <b>片源报错 · {'已修复' if is_resolved else '不处理'}</b> <code>#{payload.issue_id}</code>"
    )
    lines = [
        *_issue_lines(payload),
        TelegramMessage.render_html(t"🧑‍🔧 <b>处理人</b>: {handler_name}"),
        _render_labeled_text_block("💬 回复", reply, limit=300),
    ]
    return _join_card_sections(header, lines, "")


def _render_media_issue_handled(
    payload: MediaIssueHandledPayload,
) -> RenderedNotification:
    """渲染 MEDIA_ISSUE_HANDLED 处理结果通知。"""
    title = "您反馈的问题已修复" if payload.is_resolved else "您反馈的问题暂不处理"
    header = TelegramMessage.render_html(
        t"{'✅' if payload.is_resolved else 'ℹ️'} <b>{title}</b>"
    )
    lines = [
        TelegramMessage.render_html(t"🎬 <b>影片</b>: {payload.media_title}"),
        TelegramMessage.render_html(t"⚠️ <b>问题</b>: {_KIND_LABELS[payload.kind]}"),
        TelegramMessage.render_html(t"🖥️ <b>服务器</b>: {payload.server_name}"),
        _render_labeled_text_block("💬 管理员回复", payload.reply, limit=300),
    ]
    footer = "如仍有问题，可以重新提交。" if payload.is_resolved else ""
    return _make_rendered(
        NotificationEvent.MEDIA_ISSUE_HANDLED,
        title=title,
        telegram_html=_join_card_sections(header, lines, footer),
        action_url=payload.action_url,
    )

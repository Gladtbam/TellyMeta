"""积分限时折扣的主群置顶公告，以及到点启停。"""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from core.economy_policy import PointsDiscountSnapshot, apply_points_discount
from core.telegram_message import TelegramMessage
from core.time_utils import format_local, utc_now
from repositories.config_repo import ConfigRepository
from repositories.settings_schema import POINTS
from repositories.telegram_repo import TelegramRepository
from services.job_schedule import (
    remove_points_discount_jobs,
    schedule_points_discount_end_job,
    schedule_points_discount_start_job,
)
from services.pinned_announcement import PinnedAnnouncement, build_miniapp_button

DiscountCloseReason = Literal["manual", "expired", "points_disabled"]

_CLOSE_REASONS: dict[DiscountCloseReason, str] = {
    "manual": "本轮积分限时折扣已结束，已恢复原价。",
    "expired": "本轮积分限时折扣已到截止时间，已自动恢复原价。",
    "points_disabled": "全局积分体系已关闭，本轮限时折扣已结束。",
}


def _render_open(
    snapshot: PointsDiscountSnapshot, base_score: int, *, has_button: bool
) -> str:
    scopes = "、".join(snapshot.active_scope_labels()) or "积分消费"
    score = apply_points_discount(base_score, snapshot.rate)
    end = (
        format_local(snapshot.end_at, "%Y-%m-%d %H:%M") if snapshot.end_at else "未设置"
    )
    guide = "点击下方按钮打开小程序" if has_button else "前往机器人小程序"
    return TelegramMessage.render_markdown(
        t"""\
        🎉 **积分限时折扣开启**

        折扣力度：**{snapshot.label}**
        适用范围：{scopes}
        基础积分：~~{base_score}~~ → **{score}** 积分
        截止时间：**{end}**

        请{guide}享受限时折扣。"""
    )


def _render_closed(
    snapshot: PointsDiscountSnapshot, reason: DiscountCloseReason
) -> str:
    ended_at = format_local(utc_now(), "%Y-%m-%d %H:%M")
    return TelegramMessage.render_markdown(
        t"""\
        🔒 **积分限时折扣已结束**

        原折扣力度：{snapshot.label or "限时折扣"}
        状态：{_CLOSE_REASONS[reason]}
        结束时间：{ended_at}"""
    )


def _sync_schedules(app: Any, snapshot: PointsDiscountSnapshot) -> None:
    """按最新的起止时间登记或清除定时任务。"""
    scheduler = getattr(app.state, "scheduler", None)
    remove_points_discount_jobs(scheduler)
    if snapshot.scheduled and snapshot.start_at is not None:
        schedule_points_discount_start_job(scheduler, run_date=snapshot.start_at)
    if (snapshot.active or snapshot.scheduled) and snapshot.end_at is not None:
        schedule_points_discount_end_job(scheduler, run_date=snapshot.end_at)


async def sync_points_discount_announcement(
    app: Any, session: AsyncSession, *, close_reason: DiscountCloseReason = "manual"
) -> str:
    """使主群公告与定时任务符合当前的折扣设置。

    Args:
        app: FastAPI 应用实例。
        session: 数据库会话。
        close_reason: 本次需要结束公告时，在公告中写明的原因。

    Returns:
        需要告诉管理员的问题，空字符串表示一切正常。
    """
    config_repo = ConfigRepository(session)
    snapshot = config_repo.get_points_discount_snapshot()
    _sync_schedules(app, snapshot)

    chat_id, message_id = config_repo.get_points_discount_pin_message()
    announcement = PinnedAnnouncement(
        client=getattr(app.state, "telethon_client", None),
        name="限时折扣",
        chat_id=chat_id,
        message_id=message_id,
        save=lambda chat, message: config_repo.update_points_discount_pin_message(
            chat_id=chat, message_id=message
        ),
    )
    if snapshot.active and snapshot.pin_announcement:
        base_score = int(await TelegramRepository(session).get_renew_score())
        buttons = build_miniapp_button("🚀 前往小程序查看")
        text = _render_open(snapshot, base_score, has_button=buttons is not None)
        return await announcement.publish(
            text, buttons=buttons, notify=snapshot.pin_notify
        )
    # 折扣仍在进行、只是关闭了置顶开关时，不能把公告改成“已结束”
    return await announcement.retract(
        None if snapshot.active else _render_closed(snapshot, close_reason)
    )


async def handle_points_discount_expired(app: Any, session: AsyncSession) -> None:
    """折扣到期后关闭开关并结束公告；截止时间已被延后时只重新登记任务。"""
    config_repo = ConfigRepository(session)
    snapshot = config_repo.get_points_discount_snapshot()
    if snapshot.active or snapshot.scheduled:
        _sync_schedules(app, snapshot)
        return
    if snapshot.enabled:
        await config_repo.save_group(POINTS, {"points_discount_enabled": False})
    await sync_points_discount_announcement(app, session, close_reason="expired")

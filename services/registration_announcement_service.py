"""Emby/Jellyfin 开放注册的主群置顶公告，以及到点自动关闭。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core.telegram_message import TelegramMessage
from core.time_utils import format_local, utc_now
from models.orm import (
    MEDIA_SERVER_LABELS,
    MEDIA_SERVER_TYPES,
    RegistrationMode,
    ServerInstance,
)
from repositories.server_repo import ServerRepository
from services.job_schedule import (
    remove_registration_close_job,
    schedule_registration_close_job,
)
from services.pinned_announcement import PinnedAnnouncement, build_miniapp_button

# 会对外公告的注册方式
_OPEN_MODES: frozenset[str] = frozenset(
    {RegistrationMode.OPEN, RegistrationMode.COUNT, RegistrationMode.TIME}
)
CloseReason = Literal[
    "manual", "count_exhausted", "time_expired", "server_disabled", "server_deleted"
]
_CLOSE_REASONS: dict[CloseReason, str] = {
    "manual": "本轮开放注册已关闭。",
    "count_exhausted": "本轮开放注册名额已满，已自动关闭。",
    "time_expired": "本轮限时开放注册已截止，已自动关闭。",
    "server_disabled": "该服务器已停用，开放注册已关闭。",
    "server_deleted": "该服务器已移除，开放注册已关闭。",
}


def parse_registration_deadline(raw_value: str | None) -> datetime | None:
    """解析限时开放注册截止时间戳字符串为带 UTC 时区的 datetime。

    Args:
        raw_value: 数据库 ``registration_time_limit`` 字段保存的 Unix 秒级时间戳字符串。

    Returns:
        有效正时间戳对应的 UTC ``datetime``；无效或未设置时返回 ``None``。
    """
    if raw_value is None:
        return None
    try:
        ts = float(str(raw_value).strip())
    except TypeError, ValueError:
        return None
    if ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=UTC)
    except OverflowError, OSError, ValueError:
        return None


def _is_open(server: ServerInstance) -> bool:
    """服务器是否正在开放注册。"""
    if server.server_type not in MEDIA_SERVER_TYPES or not server.is_enabled:
        return False
    if server.registration_mode == RegistrationMode.COUNT:
        return (server.registration_count_limit or 0) > 0
    if server.registration_mode == RegistrationMode.TIME:
        deadline = parse_registration_deadline(server.registration_time_limit)
        return deadline is not None and deadline > utc_now()
    return server.registration_mode in _OPEN_MODES


def _render_open(server: ServerInstance, *, has_button: bool) -> str:
    label = MEDIA_SERVER_LABELS.get(server.server_type, server.server_type)
    months = max(1, server.registration_expiry_months or 1)
    mode = "完全开放"
    if server.registration_mode == RegistrationMode.COUNT:
        remaining = server.registration_count_limit or 0
        mode = TelegramMessage.render_markdown(
            t"名额限制（剩余 **{remaining}** 个名额）"
        )
    elif server.registration_mode == RegistrationMode.TIME:
        deadline = parse_registration_deadline(server.registration_time_limit)
        end = format_local(deadline, "%Y-%m-%d %H:%M") if deadline else "未设置"
        mode = TelegramMessage.render_markdown(t"限时开放（截止至 **{end}**）")
    header = TelegramMessage.render_markdown(
        t"""\
        📢 **开放注册公告**

        服务器：**{server.name}**（{label}）
        账号有效期：**{months}** 个自然月"""
    )
    guide = "点击下方按钮打开小程序" if has_button else "前往机器人小程序"
    return f"{header}\n注册方式：{mode}\n\n请{guide}完成注册。"


def _render_closed(server: ServerInstance, reason: CloseReason) -> str:
    label = MEDIA_SERVER_LABELS.get(server.server_type, server.server_type)
    closed_at = format_local(utc_now(), "%Y-%m-%d %H:%M")
    return TelegramMessage.render_markdown(
        t"""\
        🔒 **开放注册已关闭**

        服务器：**{server.name}**（{label}）
        状态：{_CLOSE_REASONS[reason]}
        关闭时间：{closed_at}"""
    )


def _sync_schedule(app: Any, server: ServerInstance) -> None:
    """按限时注册的截止时间登记或清除自动关闭任务。"""
    scheduler = getattr(app.state, "scheduler", None)
    deadline = parse_registration_deadline(server.registration_time_limit)
    if (
        server.registration_mode == RegistrationMode.TIME
        and deadline is not None
        and _is_open(server)
    ):
        schedule_registration_close_job(scheduler, server.id, run_date=deadline)
    else:
        remove_registration_close_job(scheduler, server.id)


def _announcement(
    app: Any, repo: ServerRepository, server: ServerInstance
) -> PinnedAnnouncement:
    server_id = server.id
    return PinnedAnnouncement(
        client=getattr(app.state, "telethon_client", None),
        name="开放注册",
        chat_id=server.registration_pin_chat_id,
        message_id=server.registration_pin_message_id,
        save=lambda chat_id, message_id: repo.update(
            server_id,
            registration_pin_chat_id=chat_id,
            registration_pin_message_id=message_id,
        ),
    )


async def sync_registration_announcement(
    app: Any,
    session: AsyncSession,
    server_id: int,
    *,
    close_reason: CloseReason = "manual",
) -> str:
    """使主群公告与自动关闭任务符合服务器当前的注册设置。

    Args:
        app: FastAPI 应用实例。
        session: 数据库会话。
        server_id: 目标服务器 ID。
        close_reason: 本次需要结束公告时，在公告中写明的原因。

    Returns:
        需要告诉管理员的问题，空字符串表示一切正常。
    """
    repo = ServerRepository(session)
    server = await repo.get_by_id(server_id)
    if server is None:
        remove_registration_close_job(getattr(app.state, "scheduler", None), server_id)
        return ""
    _sync_schedule(app, server)

    is_open = _is_open(server)
    announcement = _announcement(app, repo, server)
    if is_open and server.registration_pin_announcement:
        buttons = build_miniapp_button("🚀 前往注册")
        return await announcement.publish(
            _render_open(server, has_button=buttons is not None),
            buttons=buttons,
            notify=server.registration_pin_notify,
        )
    # 仍在开放注册、只是关闭了置顶开关时，不能把公告改成“已关闭”
    return await announcement.retract(
        None if is_open else _render_closed(server, close_reason)
    )


async def close_pinned_announcement_before_delete(
    app: Any, session: AsyncSession, server_id: int
) -> None:
    """删除服务器前结束其公告，并清除自动关闭任务。"""
    remove_registration_close_job(getattr(app.state, "scheduler", None), server_id)
    repo = ServerRepository(session)
    if server := await repo.get_by_id(server_id):
        await _announcement(app, repo, server).retract(
            _render_closed(server, "server_deleted")
        )


async def close_expired_timed_registration(
    app: Any, session: AsyncSession, server_id: int
) -> None:
    """限时注册到期后恢复默认方式并结束公告；截止时间已被延后时只重新登记任务。"""
    repo = ServerRepository(session)
    server = await repo.get_by_id(server_id)
    if server is None or server.registration_mode != RegistrationMode.TIME:
        return
    deadline = parse_registration_deadline(server.registration_time_limit)
    if deadline is not None and deadline > utc_now():
        _sync_schedule(app, server)
        return
    await repo.update(server.id, registration_mode=RegistrationMode.DEFAULT)
    await sync_registration_announcement(
        app, session, server.id, close_reason="time_expired"
    )
    logger.info("服务器 {} 的限时开放注册已截止，恢复为默认方式", server.name)

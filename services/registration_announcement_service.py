"""Emby/Jellyfin 开放注册主群公告发送、置顶维护与自动关闭服务。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import Button, errors

from core.config import get_settings
from core.telegram_message import TelegramMessage
from core.time_utils import format_local, utc_now
from models.orm import RegistrationMode, ServerInstance, ServerType
from repositories.server_repo import ServerRepository

# 触发开放注册公告置顶能力的注册模式集合
OPEN_ANNOUNCEMENT_MODES: frozenset[str] = frozenset(
    {
        RegistrationMode.OPEN,
        RegistrationMode.COUNT,
        RegistrationMode.TIME,
    }
)

# 支持开放注册公告的媒体服务器类型
MEDIA_SERVER_TYPES: frozenset[str] = frozenset(
    {
        ServerType.EMBY,
        ServerType.JELLYFIN,
    }
)

CloseReason = Literal[
    "manual",
    "count_exhausted",
    "time_expired",
    "server_disabled",
    "server_deleted",
    "pin_disabled",
]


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


def is_server_open_for_announcement(
    server: ServerInstance,
    *,
    now: datetime | None = None,
) -> bool:
    """判断服务器当前是否处于可对外公告的活跃开放注册状态。

    Args:
        server: 服务器实例 ORM 对象。
        now: 可选当前 UTC 时间（测试注入用，默认取 ``utc_now()``）。

    Returns:
        仅当服务器为已启用的 Emby/Jellyfin 且处于有效的 ``open`` / ``count`` / ``time`` 状态时返回 ``True``。
    """
    if server.server_type not in MEDIA_SERVER_TYPES or not server.is_enabled:
        return False
    mode = server.registration_mode
    if mode not in OPEN_ANNOUNCEMENT_MODES:
        return False
    if mode == RegistrationMode.COUNT:
        return int(server.registration_count_limit or 0) > 0
    if mode == RegistrationMode.TIME:
        deadline = parse_registration_deadline(server.registration_time_limit)
        current_now = now or utc_now()
        return deadline is not None and deadline > current_now
    return True


def _server_type_label(server_type: str | None) -> str:
    """将内部服务器类型值转为展示文案。"""
    if server_type == ServerType.EMBY:
        return "Emby"
    if server_type == ServerType.JELLYFIN:
        return "Jellyfin"
    return str(server_type or "媒体服务器")


def _build_register_buttons() -> list[list[Any]] | None:
    """构造主群开放注册公告附带的 Mini App 跳转按钮（未配置 WebApp 时返回 None）。"""
    settings = get_settings()
    clean_bot_name = (settings.telegram_bot_name or "").lstrip("@").strip()
    webapp_url = (settings.telegram_webapp_url or "").strip()
    if not clean_bot_name or not webapp_url:
        return None
    return [[Button.url("🚀 前往注册", f"https://t.me/{clean_bot_name}?startapp")]]


def render_open_announcement(server: ServerInstance) -> str:
    """渲染开放注册期间的主群置顶公告 Markdown 文本。

    Args:
        server: 处于活跃开放注册状态的服务器实例。

    Returns:
        经 ``TelegramMessage`` 自动转义后的 Markdown 公告文本。
    """
    server_type_text = _server_type_label(server.server_type)
    expiry_months = max(1, int(server.registration_expiry_months or 1))
    mode = server.registration_mode

    if mode == RegistrationMode.COUNT:
        remaining = max(0, int(server.registration_count_limit or 0))
        mode_line = TelegramMessage.render_markdown(
            t"注册方式：名额限制（剩余 **{remaining}** 个名额）"
        )
    elif mode == RegistrationMode.TIME:
        deadline = parse_registration_deadline(server.registration_time_limit)
        deadline_text = (
            format_local(deadline, "%Y-%m-%d %H:%M")
            if deadline is not None
            else "未设置"
        )
        mode_line = TelegramMessage.render_markdown(
            t"注册方式：限时开放（截止至 **{deadline_text}**）"
        )
    else:
        mode_line = "注册方式：完全开放"

    header_block = TelegramMessage.render_markdown(
        t"""\
        📢 **开放注册公告**

        服务器：**{server.name}**（{server_type_text}）
        账号有效期：**{expiry_months}** 个自然月"""
    )
    footer = (
        "请点击下方按钮打开小程序完成注册。"
        if _build_register_buttons()
        else "请前往机器人小程序完成注册。"
    )
    return f"{header_block}\n{mode_line}\n\n{footer}"


def render_closed_announcement(
    server_name: str,
    server_type: str | None,
    *,
    reason: CloseReason,
) -> str:
    """渲染开放注册关闭后用于回写原公告的 Markdown 文本。

    Args:
        server_name: 服务器显示名称。
        server_type: 服务器类型枚举值。
        reason: 关闭原因标识。

    Returns:
        经 ``TelegramMessage`` 自动转义后的关闭状态公告文本。
    """
    server_type_text = _server_type_label(server_type)
    reason_map: dict[CloseReason, str] = {
        "count_exhausted": "本轮开放注册名额已满，已自动关闭。",
        "time_expired": "本轮限时开放注册已截止，已自动关闭。",
        "server_disabled": "该服务器已停用，开放注册已关闭。",
        "server_deleted": "该服务器已移除，开放注册已关闭。",
        "manual": "本轮开放注册已关闭。",
        "pin_disabled": "本轮开放注册已关闭。",
    }
    reason_text = reason_map.get(reason, "本轮开放注册已关闭。")
    closed_at = format_local(utc_now(), "%Y-%m-%d %H:%M")
    return TelegramMessage.render_markdown(
        t"""\
        🔒 **开放注册已关闭**

        服务器：**{server_name}**（{server_type_text}）
        状态：{reason_text}
        关闭时间：{closed_at}"""
    )


def _sync_registration_close_schedule(app: Any, server: ServerInstance) -> None:
    """按服务器当前限时注册配置同步或清理 APScheduler 定时关闭任务。"""
    from core.scheduler_jobs import (
        remove_registration_close_job,
        schedule_registration_close_job,
    )

    scheduler = getattr(getattr(app, "state", None), "scheduler", None)
    if scheduler is None:
        return
    if (
        server.server_type in MEDIA_SERVER_TYPES
        and server.is_enabled
        and server.registration_mode == RegistrationMode.TIME
    ):
        deadline = parse_registration_deadline(server.registration_time_limit)
        if deadline is not None and deadline > utc_now():
            schedule_registration_close_job(scheduler, server.id, run_date=deadline)
            return
    remove_registration_close_job(scheduler, server.id)


async def _send_and_pin_announcement(
    telethon_client: Any,
    repo: ServerRepository,
    server: ServerInstance,
) -> dict[str, Any]:
    """向主群发送开放注册公告并置顶，同时持久化消息 ID 追踪信息。"""
    settings = get_settings()
    chat_id = int(getattr(settings, "telegram_chat_id", 0) or 0)
    if telethon_client is None or chat_id == 0:
        logger.warning(
            "无法发送服务器 {} 的开放注册置顶公告：Telethon 客户端或主群 ID 未就绪",
            server.id,
        )
        return {
            "action": "skipped",
            "warning": "主群或 Telegram 客户端未就绪，未发送开放注册置顶公告",
        }

    text = render_open_announcement(server)
    buttons = _build_register_buttons()
    try:
        sent_msg = await telethon_client.send_message(
            chat_id,
            text,
            buttons=buttons,
            parse_mode="markdown",
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("发送服务器 {} 开放注册公告失败: {}", server.id, exc)
        return {
            "action": "error",
            "warning": "发送主群开放注册公告失败，请检查机器人主群发言权限",
        }

    message_id = getattr(sent_msg, "id", None)
    if not isinstance(message_id, int) or message_id <= 0:
        logger.warning(
            "服务器 {} 开放注册公告未返回有效消息 ID: {!r}", server.id, message_id
        )
        return {
            "action": "sent_no_id",
            "warning": "公告已发送但未获取到消息 ID，无法自动置顶",
        }

    warning = ""
    try:
        await telethon_client.pin_message(chat_id, message_id, notify=True)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning(
            "置顶服务器 {} 开放注册公告失败 (chat_id={}, message_id={}): {}",
            server.id,
            chat_id,
            message_id,
            exc,
        )
        warning = "公告已发送到主群，但置顶失败（请确认机器人具备群消息置顶权限）"

    await repo.update_registration_pin_message(
        server.id,
        chat_id=chat_id,
        message_id=message_id,
    )
    return {"action": "pinned", "warning": warning}


async def _unpin_and_optionally_mark_closed(
    telethon_client: Any,
    *,
    chat_id: int,
    message_id: int,
    server_id: int,
    server_name: str,
    server_type: str | None,
    reason: CloseReason,
    mark_closed: bool,
) -> str:
    """取消置顶原开放注册公告，并在注册确实关闭时回写关闭状态文案。"""
    if telethon_client is None:
        return "Telegram 客户端未就绪，未能取消主群公告置顶"

    warnings: list[str] = []
    try:
        await telethon_client.unpin_message(chat_id, message_id)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning(
            "取消服务器 {} 开放注册公告置顶失败 (chat_id={}, message_id={}): {}",
            server_id,
            chat_id,
            message_id,
            exc,
        )
        warnings.append("取消置顶原公告失败")

    if mark_closed:
        closed_text = render_closed_announcement(
            server_name,
            server_type,
            reason=reason,
        )
        try:
            await telethon_client.edit_message(
                chat_id,
                message_id,
                closed_text,
                clear_buttons=True,
                parse_mode="markdown",
            )
        except errors.MessageNotModifiedError:
            pass
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                "回写服务器 {} 开放注册已关闭公告失败 (chat_id={}, message_id={}): {}",
                server_id,
                chat_id,
                message_id,
                exc,
            )
            warnings.append("编辑原公告为已关闭状态失败")

    return "，".join(warnings)


async def sync_registration_announcement(
    app: Any,
    session: AsyncSession,
    server_id: int,
    *,
    close_reason: CloseReason = "manual",
    sync_schedule: bool = True,
) -> dict[str, Any]:
    """根据服务器最新注册策略与置顶开关同步主群公告、置顶状态与限时关闭调度。

    Args:
        app: FastAPI 应用实例（用于访问 ``telethon_client`` 与 ``scheduler``）。
        session: 异步数据库会话。
        server_id: 目标服务器 ID。
        close_reason: 当本次同步导致取消置顶并关闭公告时的原因标识。
        sync_schedule: 是否同步维护限时开放注册的定时关闭任务。

    Returns:
        包含 ``action`` 与可选 ``warning`` 提示文案的结果字典。
    """
    repo = ServerRepository(session)
    server = await repo.get_by_id(server_id)
    if server is None:
        if sync_schedule:
            from core.scheduler_jobs import remove_registration_close_job

            remove_registration_close_job(
                getattr(getattr(app, "state", None), "scheduler", None),
                server_id,
            )
        return {"action": "noop", "warning": ""}

    if sync_schedule:
        _sync_registration_close_schedule(app, server)

    telethon_client = getattr(getattr(app, "state", None), "telethon_client", None)
    has_pinned = bool(
        server.registration_pin_chat_id and server.registration_pin_message_id
    )
    is_open = is_server_open_for_announcement(server)
    should_be_pinned = bool(server.registration_pin_announcement) and is_open

    if should_be_pinned and not has_pinned:
        return await _send_and_pin_announcement(telethon_client, repo, server)

    if should_be_pinned and has_pinned:
        if telethon_client is None:
            return {"action": "skipped", "warning": ""}
        chat_id = int(server.registration_pin_chat_id or 0)
        message_id = int(server.registration_pin_message_id or 0)
        text = render_open_announcement(server)
        buttons = _build_register_buttons()
        try:
            await telethon_client.edit_message(
                chat_id,
                message_id,
                text,
                buttons=buttons,
                parse_mode="markdown",
            )
            return {"action": "updated", "warning": ""}
        except errors.MessageNotModifiedError:
            return {"action": "unchanged", "warning": ""}
        except errors.MessageIdInvalidError:
            # 原公告在群内已被手动删除，清理旧追踪并补发一条新置顶公告
            logger.warning(
                "服务器 {} 原开放注册置顶公告已不存在 (message_id={})，尝试重新发布",
                server.id,
                message_id,
            )
            await repo.update_registration_pin_message(
                server.id, chat_id=None, message_id=None
            )
            return await _send_and_pin_announcement(telethon_client, repo, server)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                "更新服务器 {} 开放注册置顶公告失败 (chat_id={}, message_id={}): {}",
                server.id,
                chat_id,
                message_id,
                exc,
            )
            return {"action": "error", "warning": "更新主群置顶公告内容失败"}

    if not should_be_pinned and has_pinned:
        chat_id = int(server.registration_pin_chat_id or 0)
        message_id = int(server.registration_pin_message_id or 0)
        # 仅当服务器仍处于开放注册（仅关闭了置顶开关）时只取消置顶；若注册本身已关闭则同步回写已关闭文案
        mark_closed = not is_open
        effective_reason: CloseReason = (
            "pin_disabled"
            if is_open
            else ("manual" if close_reason == "pin_disabled" else close_reason)
        )
        warning = await _unpin_and_optionally_mark_closed(
            telethon_client,
            chat_id=chat_id,
            message_id=message_id,
            server_id=server.id,
            server_name=server.name,
            server_type=server.server_type,
            reason=effective_reason,
            mark_closed=mark_closed,
        )
        await repo.update_registration_pin_message(
            server.id, chat_id=None, message_id=None
        )
        return {
            "action": "closed" if mark_closed else "unpinned",
            "warning": warning,
        }

    return {"action": "noop", "warning": ""}


async def close_pinned_announcement_before_delete(
    app: Any,
    session: AsyncSession,
    server_id: int,
) -> None:
    """在删除服务器记录前清理其定时关闭任务，并取消置顶且标记原公告已关闭。

    Args:
        app: FastAPI 应用实例。
        session: 异步数据库会话。
        server_id: 即将删除的服务器 ID。
    """
    from core.scheduler_jobs import remove_registration_close_job

    remove_registration_close_job(
        getattr(getattr(app, "state", None), "scheduler", None),
        server_id,
    )
    repo = ServerRepository(session)
    server = await repo.get_by_id(server_id)
    if server is None:
        return
    if not (server.registration_pin_chat_id and server.registration_pin_message_id):
        return

    telethon_client = getattr(getattr(app, "state", None), "telethon_client", None)
    await _unpin_and_optionally_mark_closed(
        telethon_client,
        chat_id=int(server.registration_pin_chat_id),
        message_id=int(server.registration_pin_message_id),
        server_id=server.id,
        server_name=server.name,
        server_type=server.server_type,
        reason="server_deleted",
        mark_closed=True,
    )
    await repo.update_registration_pin_message(server.id, chat_id=None, message_id=None)


async def close_expired_timed_registration(
    app: Any,
    session: AsyncSession,
    server_id: int,
) -> bool:
    """检查并自动关闭已过截止时间的限时开放注册，同时取消置顶并回写公告。

    Args:
        app: FastAPI 应用实例。
        session: 异步数据库会话。
        server_id: 目标服务器 ID。

    Returns:
        若实际执行了自动关闭则返回 ``True``，否则返回 ``False``。
    """
    repo = ServerRepository(session)
    server = await repo.get_by_id(server_id)
    if server is None or server.server_type not in MEDIA_SERVER_TYPES:
        return False
    if server.registration_mode != RegistrationMode.TIME:
        return False
    deadline = parse_registration_deadline(server.registration_time_limit)
    if deadline is not None and deadline > utc_now():
        # 截止时间在未来（可能被管理员延后），重新校准调度时间后退出
        _sync_registration_close_schedule(app, server)
        return False

    await repo.update_policy_config(server.id, mode=RegistrationMode.DEFAULT)
    await sync_registration_announcement(
        app,
        session,
        server.id,
        close_reason="time_expired",
    )
    logger.info(
        "服务器 {} ({}) 限时开放注册已截止，已自动恢复默认模式并同步公告状态",
        server.name,
        server.id,
    )
    return True

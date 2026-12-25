"""积分限时折扣主群置顶公告发送、原地刷新与定时启停服务。"""

from __future__ import annotations

from typing import Any, Literal

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import Button, errors

from core.config import get_settings
from core.economy_policy import PointsDiscountSnapshot, apply_points_discount
from core.telegram_message import TelegramMessage
from core.time_utils import format_local, utc_now
from repositories.config_repo import ConfigRepository
from repositories.telegram_repo import TelegramRepository
from services.job_schedule import (
    remove_points_discount_jobs,
    schedule_points_discount_end_job,
    schedule_points_discount_start_job,
)

DiscountCloseReason = Literal["manual", "expired", "points_disabled", "pin_disabled"]


def _build_miniapp_buttons() -> list[list[Any]] | None:
    """构造主群折扣公告附带的 Mini App 跳转按钮（未配置 WebApp 时返回 None）。"""
    settings = get_settings()
    clean_bot_name = (settings.telegram_bot_name or "").lstrip("@").strip()
    webapp_url = (settings.telegram_webapp_url or "").strip()
    if not clean_bot_name or not webapp_url:
        return None
    return [
        [Button.url("🚀 前往小程序查看", f"https://t.me/{clean_bot_name}?startapp")]
    ]


def render_discount_open_announcement(
    snapshot: PointsDiscountSnapshot,
    *,
    base_score: int,
) -> str:
    """渲染积分限时折扣开启期间的主群置顶公告 Markdown 文本。"""
    scopes_text = "、".join(snapshot.active_scope_labels()) or "积分消费"
    discounted_score = apply_points_discount(base_score, snapshot.rate)
    end_text = (
        format_local(snapshot.end_at, "%Y-%m-%d %H:%M")
        if snapshot.end_at is not None
        else "未设置"
    )
    footer = (
        "请点击下方按钮打开小程序享受限时折扣。"
        if _build_miniapp_buttons()
        else "请前往机器人小程序享受限时折扣。"
    )
    return TelegramMessage.render_markdown(
        t"""\
        🎉 **积分限时折扣开启**

        折扣力度：**{snapshot.label}**
        适用范围：{scopes_text}
        基础积分：~~{base_score}~~ → **{discounted_score}** 积分
        截止时间：**{end_text}**

        {footer}"""
    )


def render_discount_closed_announcement(
    snapshot: PointsDiscountSnapshot,
    *,
    reason: DiscountCloseReason,
) -> str:
    """渲染积分限时折扣结束后用于回写原置顶公告的 Markdown 文本。"""
    reason_map: dict[DiscountCloseReason, str] = {
        "expired": "本轮积分限时折扣已到截止时间，已自动恢复原价。",
        "points_disabled": "全局积分体系已关闭，本轮限时折扣已结束。",
        "manual": "本轮积分限时折扣已结束，已恢复原价。",
        "pin_disabled": "本轮积分限时折扣已结束。",
    }
    reason_text = reason_map.get(reason, "本轮积分限时折扣已结束，已恢复原价。")
    ended_at = format_local(utc_now(), "%Y-%m-%d %H:%M")
    label_text = snapshot.label or "限时折扣"
    return TelegramMessage.render_markdown(
        t"""\
        🔒 **积分限时折扣已结束**

        原折扣力度：{label_text}
        状态：{reason_text}
        结束时间：{ended_at}"""
    )


def _sync_discount_schedules(app: Any, snapshot: PointsDiscountSnapshot) -> None:
    """按最新折扣起止时间同步或清理 APScheduler 定时开始/结束任务。"""

    scheduler = getattr(getattr(app, "state", None), "scheduler", None)
    if scheduler is None:
        return
    remove_points_discount_jobs(scheduler)
    if snapshot.scheduled and snapshot.start_at is not None:
        schedule_points_discount_start_job(scheduler, run_date=snapshot.start_at)
    if (snapshot.active or snapshot.scheduled) and snapshot.end_at is not None:
        schedule_points_discount_end_job(scheduler, run_date=snapshot.end_at)


async def _send_and_pin_discount_announcement(
    telethon_client: Any,
    config_repo: ConfigRepository,
    snapshot: PointsDiscountSnapshot,
    *,
    base_score: int,
) -> dict[str, Any]:
    """向主群发送积分限时折扣公告并置顶，持久化追踪信息。"""
    settings = get_settings()
    chat_id = int(getattr(settings, "telegram_chat_id", 0) or 0)
    if telethon_client is None or chat_id == 0:
        logger.warning("无法发送积分限时折扣置顶公告：Telethon 客户端或主群 ID 未就绪")
        return {
            "action": "skipped",
            "warning": "主群或 Telegram 客户端未就绪，未发送折扣置顶公告",
        }

    text = render_discount_open_announcement(snapshot, base_score=base_score)
    buttons = _build_miniapp_buttons()
    try:
        sent_msg = await telethon_client.send_message(
            chat_id,
            text,
            buttons=buttons,
            parse_mode="markdown",
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("发送积分限时折扣公告失败: {}", exc)
        return {
            "action": "error",
            "warning": "发送主群折扣公告失败，请检查机器人主群发言权限",
        }

    message_id = getattr(sent_msg, "id", None)
    if not isinstance(message_id, int) or message_id <= 0:
        return {
            "action": "sent_no_id",
            "warning": "折扣公告已发送但未获取到消息 ID，无法自动置顶",
        }

    warning = ""
    try:
        await telethon_client.pin_message(
            chat_id, message_id, notify=snapshot.pin_notify
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning(
            "置顶积分限时折扣公告失败 (chat_id={}, message_id={}): {}",
            chat_id,
            message_id,
            exc,
        )
        warning = "折扣公告已发送到主群，但置顶失败（请确认机器人具备群消息置顶权限）"

    await config_repo.update_points_discount_pin_message(
        chat_id=chat_id,
        message_id=message_id,
    )
    return {"action": "pinned", "warning": warning}


async def _unpin_and_optionally_mark_discount_closed(
    telethon_client: Any,
    *,
    chat_id: int,
    message_id: int,
    snapshot: PointsDiscountSnapshot,
    reason: DiscountCloseReason,
    mark_closed: bool,
) -> str:
    """取消置顶原积分折扣公告，并在活动确实结束时回写已结束状态。"""
    if telethon_client is None:
        return "Telegram 客户端未就绪，未能取消折扣公告置顶"

    warnings: list[str] = []
    try:
        await telethon_client.unpin_message(chat_id, message_id)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning(
            "取消积分折扣公告置顶失败 (chat_id={}, message_id={}): {}",
            chat_id,
            message_id,
            exc,
        )
        warnings.append("取消置顶原折扣公告失败")

    if mark_closed:
        closed_text = render_discount_closed_announcement(snapshot, reason=reason)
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
                "回写积分折扣已结束公告失败 (chat_id={}, message_id={}): {}",
                chat_id,
                message_id,
                exc,
            )
            warnings.append("编辑原折扣公告为已结束状态失败")

    return "，".join(warnings)


async def sync_points_discount_announcement(
    app: Any,
    session: AsyncSession,
    *,
    close_reason: DiscountCloseReason = "manual",
    sync_schedule: bool = True,
) -> dict[str, Any]:
    """根据当前积分限时折扣配置同步主群置顶公告与定时启停调度。

    Args:
        app: FastAPI 应用实例。
        session: 异步数据库会话。
        close_reason: 当本次同步导致取消置顶并结束公告时的原因标识。
        sync_schedule: 是否同步更新 APScheduler 定时开始/结束任务。

    Returns:
        包含 ``action`` 与可选 ``warning`` 提示文案的结果字典。
    """
    config_repo = ConfigRepository(session)
    snapshot = await config_repo.get_points_discount_snapshot()

    if sync_schedule:
        _sync_discount_schedules(app, snapshot)

    telethon_client = getattr(getattr(app, "state", None), "telethon_client", None)
    pin_chat_id, pin_msg_id = await config_repo.get_points_discount_pin_message()
    has_pinned = bool(pin_chat_id and pin_msg_id)
    should_be_pinned = bool(snapshot.active and snapshot.pin_announcement)

    if should_be_pinned and not has_pinned:
        base_score = int(await TelegramRepository(session).get_renew_score())
        return await _send_and_pin_discount_announcement(
            telethon_client,
            config_repo,
            snapshot,
            base_score=base_score,
        )

    if should_be_pinned and has_pinned:
        if telethon_client is None:
            return {"action": "skipped", "warning": ""}
        assert pin_chat_id is not None and pin_msg_id is not None
        base_score = int(await TelegramRepository(session).get_renew_score())
        text = render_discount_open_announcement(snapshot, base_score=base_score)
        buttons = _build_miniapp_buttons()
        try:
            await telethon_client.edit_message(
                pin_chat_id,
                pin_msg_id,
                text,
                buttons=buttons,
                parse_mode="markdown",
            )
            return {"action": "updated", "warning": ""}
        except errors.MessageNotModifiedError:
            return {"action": "unchanged", "warning": ""}
        except errors.MessageIdInvalidError:
            logger.warning(
                "原积分限时折扣公告已不存在 (message_id={})，尝试重新发布",
                pin_msg_id,
            )
            await config_repo.update_points_discount_pin_message(
                chat_id=None, message_id=None
            )
            return await _send_and_pin_discount_announcement(
                telethon_client,
                config_repo,
                snapshot,
                base_score=base_score,
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("更新积分限时折扣置顶公告失败: {}", exc)
            return {"action": "error", "warning": "更新主群折扣公告内容失败"}

    if not should_be_pinned and has_pinned:
        assert pin_chat_id is not None and pin_msg_id is not None
        # 若活动仍在生效期且仅取消了置顶开关，只取消置顶，不误改为“已结束”
        mark_closed = not snapshot.active
        effective_reason: DiscountCloseReason = (
            "pin_disabled"
            if snapshot.active
            else ("manual" if close_reason == "pin_disabled" else close_reason)
        )
        warning = await _unpin_and_optionally_mark_discount_closed(
            telethon_client,
            chat_id=pin_chat_id,
            message_id=pin_msg_id,
            snapshot=snapshot,
            reason=effective_reason,
            mark_closed=mark_closed,
        )
        await config_repo.update_points_discount_pin_message(
            chat_id=None, message_id=None
        )
        return {
            "action": "closed" if mark_closed else "unpinned",
            "warning": warning,
        }

    return {"action": "noop", "warning": ""}


async def handle_points_discount_expired(app: Any, session: AsyncSession) -> bool:
    """检查已到期的积分限时折扣，自动关闭开关并取消置顶回写公告。"""
    config_repo = ConfigRepository(session)
    snapshot = await config_repo.get_points_discount_snapshot()
    if snapshot.active or snapshot.scheduled:
        _sync_discount_schedules(app, snapshot)
        return False

    if snapshot.enabled:
        await config_repo.set_settings(
            ConfigRepository.KEY_POINTS_DISCOUNT_ENABLED, "false"
        )
    res = await sync_points_discount_announcement(
        app,
        session,
        close_reason="expired",
    )
    return snapshot.enabled or res.get("action") == "closed"

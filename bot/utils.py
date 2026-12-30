import asyncio
from types import NoneType
from typing import Any

from loguru import logger
from telethon import errors
from telethon.tl.types import MessageMediaWebPage

from core.task_utils import create_background_task


async def _delayed_delete(message, delay: int = 10) -> None:
    """延迟删除消息"""
    await asyncio.sleep(delay)
    await safe_delete(message)


def _schedule_delayed_delete(message: Any, delay: int | None) -> None:
    """为已发送消息登记延迟删除任务。

    Args:
        message: Telethon 返回的消息对象。
        delay: 延迟删除秒数；为 ``None`` 或非正数时不调度自动删除。
    """
    if message is None or delay is None or delay <= 0:
        return
    create_background_task(_delayed_delete(message, delay))


def has_attachment(message) -> bool:
    """消息是否带有图片、文件等附件；链接预览不算。"""
    return not isinstance(message.media, (NoneType, MessageMediaWebPage))


async def safe_respond(
    event, msg: str, delete_after: int | None = 10, *, topic_id: int | None = None
):
    """安全发送消息并在指定时间后删除；``topic_id`` 指定要发到的话题"""
    try:
        message = await event.respond(msg, parse_mode="markdown", reply_to=topic_id)
        _schedule_delayed_delete(message, delete_after)
        return message
    except (errors.FloodWaitError, errors.RPCError) as e:
        logger.warning("发送消息失败: {}", e)


async def safe_reply(event, msg: str, delete_after: int | None = 10):
    """安全回复消息并在指定时间后删除"""
    try:
        message = await event.reply(msg, parse_mode="markdown")
        _schedule_delayed_delete(message, delete_after)
        return message
    except (errors.FloodWaitError, errors.RPCError) as e:
        logger.warning("发送消息失败: {}", e)


async def safe_respond_keyboard(
    event, msg: str, keyboard, delete_after: int | None = 60
):
    """安全发送带按钮的消息并在指定时间后删除"""
    try:
        message = await event.respond(msg, buttons=keyboard, parse_mode="markdown")
        _schedule_delayed_delete(message, delete_after)
        return message
    except (errors.FloodWaitError, errors.RPCError) as e:
        logger.warning("发送消息失败: {}", e)


async def safe_reply_keyboard(event, msg: str, keyboard, delete_after: int | None = 60):
    """安全回复带按钮的消息并在指定时间后删除"""
    try:
        message = await event.reply(msg, buttons=keyboard, parse_mode="markdown")
        _schedule_delayed_delete(message, delete_after)
        return message
    except (errors.FloodWaitError, errors.RPCError) as e:
        logger.warning("发送消息失败: {}", e)


async def safe_delete(message) -> None:
    """安全删除消息，忽略由于消息不存在或无权限导致的错误"""
    if not message:
        return
    try:
        await message.delete()
    except (
        errors.MessageDeleteForbiddenError,
        errors.MessageNotModifiedError,
        ValueError,
    ):
        # 忽略无法删除或未修改的错误
        pass
    except errors.RPCError as e:
        # 记录其他 RPC 错误但不要崩溃
        logger.warning(t"删除消息失败 (RPCError): {e}")

import asyncio
from types import NoneType
from typing import Any

from loguru import logger
from telethon import errors
from telethon.extensions import html as telethon_html
from telethon.tl.types import MessageMediaWebPage

from core.task_utils import create_background_task
from core.telegram_message import TelegramMessage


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
    event,
    msg: str,
    delete_after: int | None = 10,
    *,
    buttons: Any = None,
    topic_id: int | None = None,
):
    """安全发送消息并在指定时间后删除；``topic_id`` 指定要发到的话题"""
    try:
        message = await event.respond(
            msg, buttons=buttons, parse_mode="markdown", reply_to=topic_id
        )
    except errors.RPCError as e:
        logger.warning("发送消息失败: {}", e)
        return None
    _schedule_delayed_delete(message, delete_after)
    return message


async def safe_reply(
    event, msg: str, delete_after: int | None = 10, *, buttons: Any = None
):
    """安全回复消息并在指定时间后删除"""
    try:
        message = await event.reply(msg, buttons=buttons, parse_mode="markdown")
    except errors.RPCError as e:
        logger.warning("发送消息失败: {}", e)
        return None
    _schedule_delayed_delete(message, delete_after)
    return message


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


async def append_outcome(event: Any, outcome: str, *, buttons: Any = None) -> None:
    """在通知末尾注明处理结果并更换按钮；``outcome`` 为空时只更换按钮。"""
    message = await event.get_message()
    if message is None:
        return
    # 按原有排版重新输出再追加结果，避免通知中的设备名等内容被当作标记解析
    text = telethon_html.unparse(message.message, message.entities or [])
    if outcome:
        text += TelegramMessage.render_html(t"\n\n🛠️ {outcome}")
    try:
        await event.edit(text, parse_mode="html", buttons=buttons, link_preview=False)
    except errors.MessageNotModifiedError:
        pass
    except errors.RPCError as exc:
        # 操作已经完成，只是通知未能更新
        logger.warning("更新通知失败: {}", exc)

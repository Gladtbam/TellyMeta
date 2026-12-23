import asyncio
import io
import operator
from random import choice, randint
from typing import Any

from loguru import logger
from PIL import Image, ImageDraw, ImageFont
from telethon import errors

from core.task_utils import create_background_task

# 跟踪待自动删除消息任务: (chat_id, message_id) -> Task
_pending_delete_tasks: dict[tuple[int, int], asyncio.Task[None]] = {}


async def _delayed_delete(message, delay: int = 10) -> None:
    """延迟删除消息"""
    await asyncio.sleep(delay)
    await safe_delete(message)


def _schedule_delayed_delete(message: Any, delay: int | None) -> None:
    """为已发送消息登记延迟删除任务，支持后续按聊天与消息 ID 取消。

    Args:
        message: Telethon 返回的消息对象。
        delay: 延迟删除秒数；为 ``None`` 或非正数时不调度自动删除。
    """
    if message is None or delay is None or delay <= 0:
        return
    task = create_background_task(_delayed_delete(message, delay))
    chat_id = getattr(message, "chat_id", None)
    msg_id = getattr(message, "id", None)
    if isinstance(chat_id, int) and isinstance(msg_id, int):
        key = (chat_id, msg_id)
        old_task = _pending_delete_tasks.get(key)
        if old_task is not None and not old_task.done():
            old_task.cancel()
        _pending_delete_tasks[key] = task

        def _cleanup(finished: asyncio.Task[None]) -> None:
            if _pending_delete_tasks.get(key) is finished:
                _pending_delete_tasks.pop(key, None)

        task.add_done_callback(_cleanup)


def cancel_delayed_delete(chat_id: int | str | None, message_id: int | None) -> bool:
    """取消指定消息尚未触发的延迟删除任务（例如验证成功后保留欢迎消息）。

    Args:
        chat_id: 目标群组或会话 ID。
        message_id: 目标消息 ID。

    Returns:
        成功取消运行中的延迟删除任务时返回 ``True``，否则返回 ``False``。
    """
    if not isinstance(chat_id, int) or not isinstance(message_id, int):
        return False
    task = _pending_delete_tasks.pop((chat_id, message_id), None)
    if task is not None and not task.done():
        task.cancel()
        return True
    return False


async def safe_respond(event, msg: str, delete_after: int | None = 10):
    """安全发送消息并在指定时间后删除"""
    try:
        message = await event.respond(msg, parse_mode="markdown")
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


def generate_captcha(expected: int | None = None):
    """生成一个简单的数学验证码图片，返回答案和图片数据

    Args:
        expected: 指定答案，用于为已有的验证重新出题；缺省时随机出题。
    """
    num1, num2 = randint(1, 50), randint(1, 50)
    operators = choice([("+", operator.add), ("-", operator.sub), ("*", operator.mul)])
    if expected is not None:
        num1, operators = expected + num2, ("-", operator.sub)

    if operators[0] == "-" and num1 < num2:
        num1, num2 = num2, num1  # 确保结果为非负数

    question = f"{num1} {operators[0]} {num2} = ?"
    answer = str(operators[1](num1, num2))

    background_color = (255, 255, 255)
    image = Image.new("RGB", (100, 35), background_color)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default()

    # 绘制干扰元素（噪点和线）
    for _ in range(150):
        x, y = randint(0, 200), randint(0, 70)
        draw.point((x, y), fill=(randint(0, 255), randint(0, 255), randint(0, 255)))
    for _ in range(5):
        x1, y1 = randint(0, 200), randint(0, 70)
        x2, y2 = randint(0, 200), randint(0, 70)
        draw.line(
            (x1, y1, x2, y2),
            fill=(randint(0, 255), randint(0, 255), randint(0, 255)),
            width=1,
        )

    # 绘制问题文本
    text_color = (0, 0, 0)
    text_position = (20, 20)
    draw.text(text_position, question, font=font, fill=text_color)

    image_data = io.BytesIO()
    image.save(image_data, format="PNG")
    image_data.seek(0)
    image_data.name = "captcha.png"

    return answer, image_data

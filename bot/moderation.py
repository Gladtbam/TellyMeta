"""主群消息过滤：删除使用禁用指令或含有禁用内容的消息，并警告发送者。"""

import time
from collections import OrderedDict
from typing import Any

from fastapi import FastAPI
from loguru import logger
from telethon import events, utils
from telethon.tl.types import (
    MessageEntityTextUrl,
    MessageMediaContact,
    MessageMediaPoll,
    ReplyInlineMarkup,
)

from bot.utils import has_attachment, safe_delete, safe_respond
from core.config import get_settings
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from repositories.config_repo import ConfigRepository
from services.games.common import extract_message_topic_id
from services.group_filter import Violation, current_rules
from services.score_service import ScoreService

settings = get_settings()

# 本 Bot 的全部指令，包括因功能关闭而暂时不可用的；白名单不限制它们
OWN_COMMANDS = frozenset(
    {
        "ban",
        "bind",
        "box",
        "cancel",
        "change",
        "chat_id",
        "checkin",
        "del",
        "drop",
        "help",
        "info",
        "kick",
        "settle",
        "start",
        "warn",
    }
)

_NOTICE_SECONDS = 30
_MAX_REMEMBERED = 1000
# 最近处理过的违规消息与相册，避免编辑或重复推送时再次警告
_handled: OrderedDict[tuple[str, int], None] = OrderedDict()
# 仍在显示的警告提示：{用户 ID: 消失时间}
_notice_until: OrderedDict[int, float] = OrderedDict()


def _remember(records: OrderedDict[Any, Any], key: Any, value: Any = None) -> None:
    records[key] = value
    records.move_to_end(key)
    if len(records) > _MAX_REMEMBERED:
        records.popitem(last=False)


def _is_exempt(app: FastAPI, event: events.NewMessage.Event) -> bool:
    """管理员、其他 Bot，以及关联频道自动转发的消息不受限制。"""
    sender_id = event.sender_id
    # 匿名管理员以群组身份发言
    if sender_id is None or sender_id in {settings.telegram_chat_id, event.chat_id}:
        return True
    if sender_id in app.state.admin_ids or getattr(event.sender, "bot", False):
        return True
    forward = event.message.fwd_from
    origin = getattr(forward, "saved_from_peer", None)
    return (
        sender_id < 0 and origin is not None and utils.get_peer_id(origin) == sender_id
    )


def _hidden_texts(message: Any) -> list[str]:
    """收集正文以外能显示内容的地方：隐藏链接、投票、按钮与名片。"""
    texts = [
        entity.url
        for entity in message.entities or []
        if isinstance(entity, MessageEntityTextUrl)
    ]
    media = message.media
    if isinstance(media, MessageMediaPoll):
        poll = media.poll
        texts += [poll.question.text, *(answer.text.text for answer in poll.answers)]
    elif isinstance(media, MessageMediaContact):
        texts += [f"{media.first_name} {media.last_name}", media.vcard]
    if isinstance(message.reply_markup, ReplyInlineMarkup):
        for row in message.reply_markup.rows:
            for button in row.buttons:
                texts += [button.text, getattr(button.type, "url", None)]
    return [text for text in texts if text]


@TelethonClientWarper.handler(
    events.NewMessage(chats=settings.telegram_chat_id, incoming=True), first=True
)
@TelethonClientWarper.handler(
    events.MessageEdited(chats=settings.telegram_chat_id, incoming=True), first=True
)
async def group_filter_handler(app: FastAPI, event: events.NewMessage.Event) -> None:
    """检查主群消息；违规时删除、警告，并阻止其他处理器继续处理。

    Raises:
        StopPropagation: 消息违规，不再执行其中的指令，也不计入发言积分。
    """
    message = event.message
    # 收到表情回应等也会触发编辑事件，此时内容没有变化，不能追究设置名单之前的消息
    if _is_exempt(app, event) or message.edit_hide:
        return
    album = ("album", message.grouped_id) if message.grouped_id else None
    if album in _handled:
        # 只有一张图带文字，同一相册的其余图片一并删除
        await safe_delete(message)
        raise events.StopPropagation
    violation = current_rules().check(
        message.raw_text or "",
        _hidden_texts(message),
        has_media=has_attachment(message),
        own_commands=OWN_COMMANDS,
        bot_name=settings.telegram_bot_name,
    )
    if violation is None:
        return

    key = ("message", event.id)
    is_repeated = key in _handled
    _remember(_handled, key)
    if album:
        _remember(_handled, album)
    logger.info("主群消息违规，发送者 {}：{}", event.sender_id, violation.detail)
    try:
        await safe_delete(message)
        # 以频道身份发言时没有可以警告的成员
        if event.sender_id > 0 and not is_repeated:
            await _warn(app, event, violation)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # 处理失败也不能放行，否则禁用的指令仍会执行
        logger.exception("处理违规消息失败: {}", exc)
    raise events.StopPropagation


async def _warn(
    app: FastAPI, event: events.NewMessage.Event, violation: Violation
) -> None:
    """警告发送者；上一条提示消失前不再发送新的，避免提示本身刷屏。"""
    user_id = event.sender_id
    async with async_session() as session:
        result = await ScoreService(session, app.state.message_tracker).warn_member(
            user_id,
            client=app.state.telethon_client,
            penalty_switch=ConfigRepository.KEY_ENABLE_POINTS_WARN,
            reason=violation.reason,
            detail=violation.detail,
        )
    now = time.monotonic()
    if _notice_until.get(user_id, 0) > now:
        return
    _remember(_notice_until, user_id, now + _NOTICE_SECONDS)
    await safe_respond(
        event,
        result.message,
        _NOTICE_SECONDS,
        topic_id=extract_message_topic_id(event.message),
    )

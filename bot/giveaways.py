"""群里抢红包、参加抽奖与开盲盒。"""

from __future__ import annotations

import contextlib

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import errors, events

from bot.decorators import provide_db_session
from bot.utils import safe_reply
from core.config import get_settings
from core.telegram_manager import TelethonClientWarper
from services.games.common import extract_message_topic_id
from services.giveaways.blind_boxes import OPEN_CALLBACK, BlindBoxService, is_open
from services.giveaways.lotteries import JOIN_CALLBACK, LotteryService
from services.giveaways.red_packets import CLAIM_CALLBACK, RedPacketService
from services.result import Result

settings = get_settings()


async def _answer(event: events.CallbackQuery.Event, result: Result) -> None:
    """把结果显示给点击者；点击太久后 Telegram 不再接受回应，忽略即可。"""
    with contextlib.suppress(errors.RPCError):
        await event.answer(result.message, alert=True)


@TelethonClientWarper.handler(
    events.CallbackQuery(pattern=rf"^{CLAIM_CALLBACK}:(\d{{1,9}})$".encode())
)
@provide_db_session
async def red_packet_claim_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """抢红包。"""
    packet_id = int(event.pattern_match.group(1))  # type: ignore[union-attr]
    service = RedPacketService(app, session)
    await _answer(event, await service.claim(packet_id, int(event.sender_id or 0)))


@TelethonClientWarper.handler(
    events.CallbackQuery(pattern=rf"^{JOIN_CALLBACK}:(\d{{1,9}})$".encode())
)
@provide_db_session
async def lottery_join_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """参加抽奖。"""
    lottery_id = int(event.pattern_match.group(1))  # type: ignore[union-attr]
    service = LotteryService(app, session)
    await _answer(event, await service.join(lottery_id, int(event.sender_id or 0)))


@TelethonClientWarper.handler(
    events.NewMessage(pattern=rf"^/box({settings.telegram_bot_name})?$", incoming=True)
)
@provide_db_session
async def blind_box_handler(
    app: FastAPI, event: events.NewMessage.Event, session: AsyncSession
) -> None:
    """在群里请求一个盲盒。"""
    if not is_open():
        return  # 没有开启时按未知指令提示
    if event.chat_id != settings.telegram_chat_id:
        await safe_reply(event, "请在群组内发送 /box。")
        return
    user_id = event.sender_id or 0
    if user_id <= 0:
        await safe_reply(event, "请使用个人身份，不能以频道或匿名管理员身份开盲盒。")
        return
    refusal = await BlindBoxService(app, session).request(
        user_id, topic_id=extract_message_topic_id(event.message)
    )
    if refusal:
        await safe_reply(event, refusal)


@TelethonClientWarper.handler(
    events.CallbackQuery(pattern=rf"^{OPEN_CALLBACK}:(\d{{1,9}})$".encode())
)
@provide_db_session
async def blind_box_open_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """打开自己请求的盲盒。"""
    box_id = int(event.pattern_match.group(1))  # type: ignore[union-attr]
    service = BlindBoxService(app, session)
    await _answer(event, await service.open(box_id, int(event.sender_id or 0)))

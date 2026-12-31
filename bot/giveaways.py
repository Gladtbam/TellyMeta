"""群里抢红包与参加抽奖的按钮。"""

from __future__ import annotations

import contextlib

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import errors, events

from bot.decorators import provide_db_session
from core.telegram_manager import TelethonClientWarper
from services.giveaways.lotteries import JOIN_CALLBACK, LotteryService
from services.giveaways.red_packets import CLAIM_CALLBACK, RedPacketService
from services.result import Result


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

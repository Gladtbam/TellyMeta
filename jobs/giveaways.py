"""红包到期、抽奖开奖与启动恢复。"""

from __future__ import annotations

from fastapi import FastAPI

from core.database import async_session
from services.giveaways.lotteries import LotteryService, run_draw
from services.giveaways.red_packets import RedPacketService


async def expire_red_packet(app: FastAPI, packet_id: int) -> None:
    """红包到期，退回没抢完的积分。"""
    async with async_session() as session:
        await RedPacketService(app, session).expire(packet_id)


async def draw_lottery(app: FastAPI, lottery_id: int) -> None:
    """到达开奖时间。"""
    await run_draw(app, lottery_id)


async def recover_giveaways(app: FastAPI) -> None:
    """启动时恢复尚未结束的红包与抽奖。"""
    async with async_session() as session:
        await RedPacketService(app, session).recover()
        await LotteryService(app, session).recover()

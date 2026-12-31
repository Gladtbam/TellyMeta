"""红包到期、抽奖开奖、清理盲盒卡片与启动恢复。"""

from __future__ import annotations

from fastapi import FastAPI

from core.database import async_session
from services.giveaways.blind_boxes import BlindBoxService
from services.giveaways.lotteries import LotteryService, run_draw
from services.giveaways.red_packets import RedPacketService


async def expire_red_packet(app: FastAPI, packet_id: int) -> None:
    """红包到期，退回没抢完的积分。"""
    async with async_session() as session:
        await RedPacketService(app, session).expire(packet_id)


async def draw_lottery(app: FastAPI, lottery_id: int) -> None:
    """到达开奖时间。"""
    await run_draw(app, lottery_id)


async def clean_blind_box(app: FastAPI, box_id: int) -> None:
    """收回没有打开的盲盒，或删除已经展示够久的结果。"""
    async with async_session() as session:
        await BlindBoxService(app, session).clean(box_id)


async def recover_giveaways(app: FastAPI) -> None:
    """启动时恢复尚未结束的红包、抽奖与盲盒。"""
    async with async_session() as session:
        await RedPacketService(app, session).recover()
        await LotteryService(app, session).recover()
        await BlindBoxService(app, session).recover()

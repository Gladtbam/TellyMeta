"""小游戏的超时结算、阶段线索与启动恢复。"""

from __future__ import annotations

from fastapi import FastAPI
from loguru import logger

from core.database import async_session
from services.game_service import GameService


async def run_game_round_timeout(app: FastAPI, round_id: int) -> None:
    """游戏局到期。"""
    async with async_session() as session:
        await GameService(app, session).settle_or_expire_round(round_id)


async def run_game_quiz_stage(app: FastAPI, round_id: int, stage: int) -> None:
    """放出影视竞猜的下一条线索。"""
    async with async_session() as session:
        await GameService(app, session).advance_quiz_stage(round_id, stage)


async def recover_active_game_rounds(app: FastAPI) -> None:
    """启动时结束停机前还在进行的小游戏。"""
    async with async_session() as session:
        if count := await GameService(app, session).recover_active_rounds():
            logger.info("已结束停机前还在进行的 {} 局小游戏", count)

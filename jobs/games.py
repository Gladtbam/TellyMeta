"""小游戏的超时结算、阶段线索与启动恢复。"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from loguru import logger

from core.database import async_session
from services.game_service import GameService


async def run_game_round_timeout(app: FastAPI, round_id: int) -> None:
    """APScheduler 定时回调入口：在独立数据库会话中触发单局超时收口。"""
    session_factory = (
        getattr(getattr(app, "state", None), "session_factory", None) or async_session
    )
    async with session_factory() as session:
        await GameService(app, session).settle_or_expire_round(round_id)


async def run_game_quiz_stage(app: FastAPI, round_id: int, stage: int) -> None:
    """APScheduler 定时回调入口：推进影视片库竞猜的阶段线索。"""
    session_factory = (
        getattr(getattr(app, "state", None), "session_factory", None) or async_session
    )
    async with session_factory() as session:
        await GameService(app, session).advance_quiz_stage(round_id, stage)


async def recover_active_game_rounds(
    app: FastAPI, *, session_factory: Any = None
) -> int:
    """应用启动生命周期钩子：安全收口遗留进行中的限时小游戏局。"""
    resolved_factory = (
        session_factory
        or getattr(getattr(app, "state", None), "session_factory", None)
        or async_session
    )
    async with resolved_factory() as session:
        count = await GameService(app, session).recover_active_rounds()
        if count > 0:
            logger.info("启动恢复已安全收口 {} 个遗留进行中的限时小游戏局。", count)
        return count

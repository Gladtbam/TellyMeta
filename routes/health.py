"""存活检查接口，供 Docker 健康检查与外部监控使用。"""

import asyncio

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from loguru import logger
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from core.database import async_session

router = APIRouter()

_DATABASE_TIMEOUT_SECONDS = 5.0


async def _is_database_available() -> bool:
    try:
        async with (
            asyncio.timeout(_DATABASE_TIMEOUT_SECONDS),
            async_session() as session,
        ):
            await session.execute(text("SELECT 1"))
    except SQLAlchemyError, OSError:
        return False
    return True


async def find_unhealthy_parts(app: FastAPI) -> list[str]:
    """返回已停止工作的关键部分；全部正常时返回空列表。"""
    unhealthy = []
    if not await _is_database_available():
        unhealthy.append("数据库")
    if not await app.state.telethon_client.is_connected():
        unhealthy.append("Telegram 连接")
    if not app.state.scheduler.running:
        unhealthy.append("定时任务")
    return unhealthy


@router.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    """正常时返回 200，否则返回 503。

    接口无需登录，因此响应不包含具体原因，原因只在状态变化时写入日志。
    """
    state = request.app.state
    unhealthy = await find_unhealthy_parts(request.app)
    if unhealthy != getattr(state, "unhealthy_parts", []):
        if unhealthy:
            logger.error("健康检查未通过: {}", "、".join(unhealthy))
        else:
            logger.info("健康检查已恢复正常")
    state.unhealthy_parts = unhealthy
    if unhealthy:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse({"status": "ok"})

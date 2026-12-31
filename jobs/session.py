"""定时任务使用的数据库会话。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import async_session


@asynccontextmanager
async def job_session(action: str) -> AsyncIterator[AsyncSession]:
    """为一次定时任务打开会话；出错时记录日志并回滚，不向调度器抛出。

    Args:
        action: 写入错误日志的任务名称，例如 ``封禁过期媒体账号``。
    """
    async with async_session() as session:
        try:
            yield session
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("{}时出错: {}", action, exc)
            await session.rollback()

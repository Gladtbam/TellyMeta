"""红包、抽奖与盲盒测试共用的工具。"""

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from sqlalchemy import func, select

from core.database import async_session
from models.orm import TelegramUser
from tests.support import AppEnv

ADMIN, SENDER = 42, 5
MEMBERS = range(100, 110)

type Dms = dict[int, list[str]]


async def fetch(model: Any, key: Any = 1) -> Any:
    async with async_session() as session:
        return await session.get(model, key)


async def fetch_all(model: Any) -> list[Any]:
    async with async_session() as session:
        return list(await session.scalars(select(model)))


async def scores(*user_ids: int) -> list[int]:
    return [(await fetch(TelegramUser, user_id)).score for user_id in user_ids]


async def total_score() -> int:
    async with async_session() as session:
        return await session.scalar(select(func.sum(TelegramUser.score))) or 0


def cards(env: AppEnv, name: str) -> list[tuple[str, Any]]:
    """返回群里发送或编辑的内容与按钮。"""
    index = 1 if name == "send_message" else 2
    return [
        (args[index], kwargs.get("buttons"))
        for call, args, kwargs in env.telegram.calls
        if call == name
    ]


async def click(
    handler: Callable[..., Awaitable[None]], env: AppEnv, user_id: int, item_id: int = 1
) -> str:
    event = SimpleNamespace(
        sender_id=user_id,
        pattern_match=SimpleNamespace(group=lambda _index: str(item_id).encode()),
        answer=AsyncMock(),
    )
    await handler(env.app, event)
    event.answer.assert_awaited_once()
    return event.answer.await_args.args[0]

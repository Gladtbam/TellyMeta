"""在后台移动与更新进行中的小游戏卡片。"""

from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI
from loguru import logger

from core.database import async_session
from core.task_utils import create_background_task
from repositories.config_repo import ConfigRepository
from services.games.common import ChatDropState, get_or_create_chat_drop_state
from services.games.rounds import GameRounds

# 两次移动至少间隔多久；聊天很快时也不会频繁重发，同时避免触发 Telegram 的限流
_MOVE_INTERVAL_SECONDS = 15.0
# 很多人同时点击时，卡片最快多久更新一次，避免触发 Telegram 的限流
_REFRESH_INTERVAL_SECONDS = 3.0


def follow_chat(app: FastAPI, topic_id: int | None) -> None:
    """群里出现一条新消息；进行中的卡片被刷走时，在后台把它移到底部。

    Args:
        app: 应用实例。
        topic_id: 新消息所在的话题；普通群为 ``None``。
    """
    state = get_or_create_chat_drop_state(app)
    if not state.has_active_round or topic_id != state.card_topic_id:
        return
    state.messages_below_card += 1
    follow = ConfigRepository.get_chat_drop_games_config()["card_follow_messages"]
    if follow and state.messages_below_card >= follow and not state.is_card_moving:
        state.is_card_moving = True
        create_background_task(_move_card(app, state))


async def _move_card(app: FastAPI, state: ChatDropState) -> None:
    try:
        # 等待期间聊天可能停下，因此到时间后再移动，而不是等下一条消息
        next_move_at = state.card_sent_at + _MOVE_INTERVAL_SECONDS
        await asyncio.sleep(max(0.0, next_move_at - time.monotonic()))
        async with async_session() as session:
            await GameRounds(app, session).move_card_down()
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("移动小游戏卡片失败")
    finally:
        state.is_card_moving = False


def refresh_card_soon(app: FastAPI, round_id: int) -> None:
    """进度有变化时在后台更新卡片；短时间内的多次变化合并为一次，最后一次也不会漏掉。"""
    state = get_or_create_chat_drop_state(app)
    if not state.is_card_refreshing:
        state.is_card_refreshing = True
        create_background_task(_refresh_card(app, state, round_id))


async def _refresh_card(app: FastAPI, state: ChatDropState, round_id: int) -> None:
    next_edit_at = (
        state.last_card_edit_at.get(round_id, 0.0) + _REFRESH_INTERVAL_SECONDS
    )
    await asyncio.sleep(max(0.0, next_edit_at - time.monotonic()))
    # 先清除标记：更新期间的变化要再更新一次
    state.is_card_refreshing = False
    try:
        async with async_session() as session:
            await GameRounds(app, session).refresh_card()
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("更新小游戏卡片失败")

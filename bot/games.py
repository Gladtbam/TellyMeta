"""聊天掉落与限时小游戏 Bot 指令及内联按钮回调处理器。"""

from __future__ import annotations

import contextlib
import time

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import errors, events

from bot.decorators import provide_db_session, require_admin
from bot.utils import safe_reply
from core.config import get_settings
from core.telegram_manager import TelethonClientWarper
from models.orm import GameType
from repositories.config_repo import ConfigRepository
from services.behavior_watch import get_behavior_watch
from services.bot_commands import command_pattern
from services.game_service import GameService
from services.games.common import extract_message_topic_id
from services.group_members import display_name_or_id, find_reward_refusal

settings = get_settings()


@TelethonClientWarper.handler(
    events.NewMessage(pattern=command_pattern("drop"), incoming=True)
)
@require_admin
@provide_db_session
async def drop_command_handler(
    app: FastAPI, event: events.NewMessage.Event, session: AsyncSession
) -> None:
    """管理员手动开局或取消当前游戏局指令（``/drop``，可加玩法名称或 ``cancel``）。"""
    if not ConfigRepository.is_chat_drop_games_enabled():
        await safe_reply(event, "聊天掉落与限时小游戏功能未开启，请先在后台启用。")
        return

    if event.chat_id != settings.telegram_chat_id:
        await safe_reply(event, "请在主群内使用 /drop 指令。")
        return

    raw_arg = (event.pattern_match.group(1) or "").strip().lower()  # type: ignore[union-attr]
    game_service = GameService(app, session)

    if raw_arg == "cancel":
        _, msg = await game_service.cancel_active_round(int(event.sender_id or 0))
        await safe_reply(event, msg)
        return

    requested_type = GameType(raw_arg) if raw_arg else None
    topic_id = extract_message_topic_id(event.message)
    ok, msg, _ = await game_service.start_round(
        requested_type,
        trigger_source="manual",
        topic_id=topic_id,
        triggered_by_user_id=int(event.sender_id or 0),
    )
    if not ok:
        await safe_reply(event, msg)


@TelethonClientWarper.handler(events.CallbackQuery(pattern=rb"^game:chest:(\d+)$"))
@provide_db_session
async def chest_claim_callback_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """处理「拼手气开宝箱」内联按钮抢夺回调。"""
    clicked_at = time.monotonic()
    round_id = int(event.pattern_match.group(1).decode("utf-8"))  # type: ignore[union-attr]
    user_id = int(event.sender_id or 0)
    # 公开群组中未加入的人也能看到并点击按钮
    if refusal := await find_reward_refusal(app, user_id):
        await event.answer(refusal, alert=True)
        return
    username = await display_name_or_id(app.state.telethon_client, user_id)

    ok, toast = await GameService(app, session).handle_chest_claim(
        round_id, user_id, username
    )
    if ok:
        get_behavior_watch(app).note_claim(
            f"game:{round_id}", user_id, clicked_at=clicked_at
        )
    with contextlib.suppress(errors.RPCError):
        await event.answer(toast, alert=not ok)


@TelethonClientWarper.handler(events.CallbackQuery(pattern=rb"^game:boss:(\d+)$"))
@provide_db_session
async def boss_attack_callback_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """处理「全群打 Boss」的攻击按钮。"""
    clicked_at = time.monotonic()
    round_id = int(event.pattern_match.group(1))  # type: ignore[union-attr]
    user_id = int(event.sender_id or 0)
    if refusal := await find_reward_refusal(app, user_id):
        await event.answer(refusal, alert=True)
        return
    username = await display_name_or_id(app.state.telethon_client, user_id)
    result = await GameService(app, session).handle_boss_attack(
        round_id, user_id, username
    )
    if result.is_hit:
        get_behavior_watch(app).note_claim(
            f"game:{round_id}", user_id, clicked_at=clicked_at
        )
    with contextlib.suppress(errors.RPCError):
        await event.answer(result.message, alert=result.is_notice)


@TelethonClientWarper.handler(events.CallbackQuery(pattern=rb"^game:claim:(\d+)$"))
@provide_db_session
async def pending_code_claim_callback_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """处理私聊失败激活码的限时本人补领内联按钮回调（ADR-0005）。"""
    award_id = int(event.pattern_match.group(1).decode("utf-8"))  # type: ignore[union-attr]
    user_id = int(event.sender_id or 0)

    _, toast = await GameService(app, session).handle_pending_code_claim(
        award_id, user_id
    )
    with contextlib.suppress(errors.RPCError):
        await event.answer(toast, alert=True)

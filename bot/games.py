"""聊天掉落与限时小游戏 Bot 指令及内联按钮回调处理器。"""

from __future__ import annotations

import contextlib

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import errors, events

from bot.decorators import provide_db_session, require_admin
from bot.utils import safe_reply
from core.config import get_settings
from core.telegram_manager import TelethonClientWarper
from models.orm import GameType
from repositories.config_repo import ConfigRepository
from services.game_service import GameService
from services.games.common import extract_message_topic_id
from services.score_service import resolve_telegram_display_name

settings = get_settings()

_DROP_GAME_MAP: dict[str, GameType] = {
    "chest": GameType.CHEST,
    "quiz": GameType.QUIZ,
    "bomb": GameType.BOMB,
    "sudoku": GameType.SUDOKU,
}


@TelethonClientWarper.handler(
    events.NewMessage(
        pattern=rf"^/drop(?:{settings.telegram_bot_name})?(?:\s+(\w+))?$",
        incoming=True,
    )
)
@require_admin
@provide_db_session
async def drop_command_handler(
    app: FastAPI, event: events.NewMessage.Event, session: AsyncSession
) -> None:
    """管理员手动开局或取消当前游戏局指令（``/drop [chest|quiz|bomb|sudoku|cancel]``）。"""
    if not await ConfigRepository(session).is_chat_drop_games_enabled():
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

    requested_type: GameType | None = None
    if raw_arg:
        requested_type = _DROP_GAME_MAP.get(raw_arg)
        if requested_type is None:
            await safe_reply(
                event,
                "参数无效，可选：`/drop`、`/drop chest`、`/drop quiz`、`/drop bomb`、`/drop sudoku` 或 `/drop cancel`。",
            )
            return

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
    round_id = int(event.pattern_match.group(1).decode("utf-8"))  # type: ignore[union-attr]
    user_id = int(event.sender_id or 0)
    client: TelethonClientWarper = app.state.telethon_client
    try:
        # 公开群组中未加入的人也能看到并点击按钮
        is_member = bool(await client.get_participant(user_id))
    except (errors.RPCError, ConnectionError, TimeoutError, ValueError) as exc:
        logger.warning("无法核验用户 {} 的群成员身份: {}", user_id, exc)
        await event.answer("暂时无法核验您的群成员身份，请稍后再试。", alert=True)
        return
    if not is_member:
        await event.answer("加入群组后才能参与。", alert=True)
        return
    username = await resolve_telegram_display_name(client, user_id)

    ok, toast = await GameService(app, session).handle_chest_claim(
        round_id, user_id, username
    )
    with contextlib.suppress(errors.RPCError):
        await event.answer(toast, alert=not ok)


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

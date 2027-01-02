import asyncio
import contextlib
import re
from typing import Any

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import errors, events

from bot.decorators import provide_db_session
from bot.utils import (
    has_attachment,
    safe_delete,
    safe_reply,
    safe_respond,
)
from core.config import get_settings
from core.telegram_manager import TelethonClientWarper
from core.telegram_message import TelegramMessage
from repositories.config_repo import ConfigRepository
from services.bot_commands import (
    command_pattern,
    describe_commands,
    find_command,
)
from services.game_service import GameService
from services.games.common import (
    extract_message_topic_id,
    get_or_create_chat_drop_state,
)
from services.games.follow import follow_chat
from services.group_filter import current_rules
from services.group_members import display_name_or_id
from services.score_service import MessageTrackingState, ScoreService
from services.verification_service import VerificationService

settings = get_settings()


@TelethonClientWarper.handler(
    events.NewMessage(pattern=command_pattern("start"), incoming=True)
)
@provide_db_session
async def start_handler(
    app: FastAPI, event: events.NewMessage.Event, session: AsyncSession
) -> None:
    """欢迎消息处理器"""
    verification_service = VerificationService(app, session)
    challenge_data = await verification_service.create_get_challenge_details(
        event.sender_id
    )
    if challenge_data is None:
        await help_handler(app, event)  # 发送帮助消息
        return
    caption, image_data, keyboard = challenge_data
    try:
        message = await event.respond(caption, file=image_data, buttons=keyboard)
    except errors.FloodWaitError as e:
        logger.warning("等待错误：等待 {} 秒", e.seconds)
        await asyncio.sleep(e.seconds)
        message = await event.respond(caption, file=image_data, buttons=keyboard)
    if event.is_private:
        await verification_service.remember_captcha(event.sender_id, message.id)


@TelethonClientWarper.handler(
    events.NewMessage(pattern=command_pattern("help"), incoming=True)
)
async def help_handler(app: FastAPI, event: events.NewMessage.Event) -> None:
    """帮助消息处理器；只显示发送者能用的指令。"""
    if event.is_private:
        is_admin = event.sender_id in app.state.admin_ids
        await safe_respond(event, describe_commands(is_admin=is_admin))
    else:
        await safe_reply(
            event,
            TelegramMessage.render_markdown(
                t"私聊我获取帮助: {settings.telegram_bot_name}"
            ),
            20,
        )


@TelethonClientWarper.handler(
    events.NewMessage(pattern=command_pattern("chat_id"), incoming=True)
)
async def chat_id_handler(app: FastAPI, event: events.NewMessage.Event) -> None:
    """群组ID处理器
    发送当前群组的ID，需在群组中使用
    """
    if event.is_private:
        await safe_reply(event, "请在群组中使用此命令以获取群组ID。")
    else:
        await safe_reply(event, f"当前群组ID: `{event.chat_id}`")


@TelethonClientWarper.handler(events.CallbackQuery(pattern=b"verify_(\\d+)"))
@provide_db_session
async def verify_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """验证码处理器：核对答案并告知结果，群内与私聊的验证消息由验证服务清理。"""
    user_id: Any = event.sender_id
    answer = event.pattern_match.group(1).decode("utf-8")  # type: ignore

    result = await VerificationService(app, session).process_verifocation_attempt(
        user_id, answer, event.message_id
    )
    try:
        await app.state.telethon_client.send_message(user_id, result.message)
    except (errors.RPCError, ConnectionError, ValueError) as exc:
        # 入群申请处理完毕后，Bot 不能再向从未点过「开始」的用户发送消息
        logger.info("无法私聊用户 {} 验证结果，改用弹窗: {}", user_id, exc)
        popup = result.message
    else:
        popup = None
    with contextlib.suppress(errors.RPCError):  # 点击后过久，弹窗已不能显示
        await event.answer(popup, alert=popup is not None)


@TelethonClientWarper.handler(
    events.NewMessage(chats=settings.telegram_chat_id, incoming=True)
)
@provide_db_session
async def group_message_handler(
    app: FastAPI, event: events.NewMessage.Event, session: AsyncSession
) -> None:
    """群组消息处理器：按开关状态累计发言积分、执行防刷屏警告检测，并按需驱动限时小游戏热路径。

    Args:
        app: FastAPI 应用实例，用于读取消息状态机、聊天掉落状态与管理员集合。
        event: Telegram 群组消息事件对象。
        session: 异步数据库会话。

    副作用：更新内存连续发言与防刷屏状态；触发刷屏阈值时回复警告并记录警告次数；
    当小游戏开启或存在进行中游戏局时，更新分话题内存掉落计数、路由同话题作答并在需要时回复 10 秒自毁提示。
    """
    if not event.message:
        return
    # 不能用 text 判断：指令带有加粗等格式时，它以格式标记开头
    is_command = (event.message.raw_text or "").lstrip().startswith("/")
    if not is_command:  # 指令消息随后会被清理，不会把卡片刷走
        follow_chat(app, extract_message_topic_id(event.message))
    if not event.message.text:
        return  # 忽略无文本的消息
    if (event.sender_id or 0) <= 0:
        return  # 以频道或匿名管理员身份发言，不是具体成员，不计分也不参与游戏

    if getattr(event, "out", False) or getattr(
        getattr(event, "sender", None), "bot", False
    ):
        return  # 忽略 Bot 自身或其它 Bot 发出的消息

    user_id = event.sender_id

    if is_command:
        return  # 指令不计发言积分，也不算连续发言
    text = event.message.text.strip()

    # 仅在总开关与群聊发言子开关均生效，且不在“不计积分”名单时累计积分；不计分时仍保留防刷屏警告检测
    chat_points_enabled = ConfigRepository.is_points_feature_enabled(
        ConfigRepository.KEY_ENABLE_POINTS_CHAT
    )
    is_unscored = current_rules().is_unscored(
        event.message.raw_text, has_media=has_attachment(event.message)
    )
    count_score = chat_points_enabled and not is_unscored

    flood_state: MessageTrackingState = app.state.message_tracker
    antiflood_service = ScoreService(session, flood_state)
    flood_result = await antiflood_service.process_message(
        user_id,
        app.state.admin_ids,
        count_score=count_score,
        client=app.state.telethon_client,
        sent_at=event.message.date,
    )
    if flood_result:
        await safe_reply(event, flood_result.message)

    # 仅在模块启用或内存标记存在活跃游戏局时进入游戏热路径，避免关闭态下每条群消息查库或查显示名
    drop_state = get_or_create_chat_drop_state(app)
    if drop_state.has_active_round or ConfigRepository.is_chat_drop_games_enabled():
        client = getattr(getattr(app, "state", None), "telethon_client", None)
        sender = getattr(event, "sender", None)
        sender_name = getattr(sender, "first_name", None) or getattr(
            sender, "username", None
        )
        username = (
            str(sender_name).strip()
            if isinstance(sender_name, str) and sender_name.strip()
            else await display_name_or_id(client, user_id)
        )
        topic_id = extract_message_topic_id(event.message)
        game_feedback = await GameService(app, session).handle_group_message(
            user_id=user_id,
            username=username,
            text=text,
            topic_id=topic_id,
            is_unscored=is_unscored,
            is_flood_spam=bool(flood_result),
        )
        if game_feedback:
            await safe_reply(event, game_feedback, delete_after=10)


@TelethonClientWarper.handler(
    events.NewMessage(pattern=r"^/(\w+)(?:@(\w+))?(?:\s+(\S)|\s*$)", incoming=True)
)
async def unknown_command_handler(app: FastAPI, event: events.NewMessage.Event) -> None:
    """说明未知或写错的指令，并清理指令消息。

    写法正确的指令由各自的处理器答复，包括对应的功能没有开启时，这里只清理消息。
    """
    name, target_bot, args = event.pattern_match.groups()  # type: ignore
    my_bot_name = settings.telegram_bot_name.lstrip("@").lower()
    if target_bot and target_bot.lower() != my_bot_name:
        return  # 发给其他 Bot 的

    command = find_command(name)
    if command is None:
        if args and not target_bot and not event.is_private:
            return  # 群里可能还有其他 Bot，例如发给音乐 Bot 的 /play 歌名
        await safe_reply(event, f"未知命令: /{name.lower()}. 使用 /help 获取帮助。")
    elif re.match(command.pattern, event.raw_text):
        pass
    elif not command.is_admin_only or event.sender_id in app.state.admin_ids:
        is_enabled = command.is_enabled()
        await safe_reply(
            event, command.explain_usage() if is_enabled else "该功能没有开启。"
        )

    await asyncio.sleep(1)
    await safe_delete(event.message)

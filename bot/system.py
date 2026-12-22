import asyncio
import contextlib
from typing import Any

from apscheduler.jobstores.base import JobLookupError
from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import errors, events

from bot.decorators import provide_db_session
from bot.utils import (
    cancel_delayed_delete,
    safe_delete,
    safe_reply,
    safe_respond,
    safe_respond_keyboard,
)
from core.config import get_settings
from core.telegram_manager import TelethonClientWarper
from core.telegram_message import TelegramMessage
from repositories.config_repo import ConfigRepository
from services.game_service import (
    GameService,
    extract_message_topic_id,
    get_or_create_chat_drop_state,
)
from services.notification_renderer import MemberLeftCleanupAuditPayload
from services.notification_service import NotificationService
from services.score_service import (
    MessageTrackingState,
    ScoreService,
    resolve_telegram_display_name,
)
from services.user_service import UserService
from services.verification_service import (
    VerificationService,
    cleanup_user_with_server_audit,
)

settings = get_settings()

# 定义不需要计数的关键词
IGNORED_KEYWORDS = ["冒泡", "冒个泡", "好", "签到", "观看度"]


@TelethonClientWarper.handler(
    events.NewMessage(
        pattern=rf"^/start({settings.telegram_bot_name})?$", incoming=True
    )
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
    image_data, keyboard = challenge_data
    try:
        await event.respond(
            "欢迎！请在 **5 分钟内**选择下方正确答案：",
            file=image_data,
            buttons=keyboard,
        )
    except errors.FloodWaitError as e:
        logger.warning("等待错误：等待 {} 秒", e.seconds)
        await asyncio.sleep(e.seconds)
        await event.respond(
            "欢迎！请在 **5 分钟内**选择下方正确答案：",
            file=image_data,
            buttons=keyboard,
        )


def _get_visible_help_lines_and_commands() -> tuple[list[str], set[str]]:
    """根据全局与积分细粒度有效开关生成可见 Bot 指令帮助列表与有效指令集。

    Returns:
        ``(help_lines, known_commands)`` 二元组；禁用积分或签到时自动隐藏对应指令。
    """
    points_enabled = ConfigRepository.is_points_enabled_from_cache()
    checkin_enabled = ConfigRepository.is_points_feature_enabled_from_cache(
        ConfigRepository.KEY_ENABLE_POINTS_CHECKIN
    )

    lines = ["/help - [私聊]帮助"]
    known_commands = {
        "start",
        "help",
        "info",
        "chat_id",
        "del",
        "warn",
        "kick",
        "ban",
        "bind",
        "cancel",
    }

    if checkin_enabled:
        lines.append("/checkin - 签到")
        known_commands.add("checkin")

    lines.extend(
        [
            "/del - [管理员]删除 Emby 账户, 需回复一个用户",
            "/warn - [管理员]警告用户, 需回复一个用户",
            "/info - [管理员]查看用户信息",
        ]
    )

    if points_enabled:
        lines.extend(
            [
                "/settle - [管理员]手动结算积分",
                "/change - [管理员]手动修改积分, 正数加负数减",
            ]
        )
        known_commands.update({"settle", "change"})

    if ConfigRepository.is_chat_drop_games_enabled_from_cache():
        lines.append(
            "/drop - [管理员]手动开启或取消限时小游戏（支持 chest/quiz/bomb/sudoku/cancel）"
        )
        known_commands.add("drop")

    lines.extend(
        [
            "/kick - [管理员]踢出用户, 需回复一个用户",
            "/ban - [管理员]封禁用户, 需回复一个用户",
            "/chat_id - 获取当前群组ID, 需在群组中使用",
        ]
    )
    return lines, known_commands


@TelethonClientWarper.handler(
    events.NewMessage(pattern=rf"^/help({settings.telegram_bot_name})?$", incoming=True)
)
async def help_handler(app: FastAPI, event: events.NewMessage.Event) -> None:
    """帮助消息处理器（按有效开关动态裁剪积分与签到命令）"""
    lines, _ = _get_visible_help_lines_and_commands()
    msg = "\n".join(lines) + "\n"

    if event.is_private:
        await safe_respond(event, msg)
    else:
        await safe_reply(
            event,
            TelegramMessage.render_markdown(
                t"私聊我获取帮助: {settings.telegram_bot_name}"
            ),
            20,
        )


@TelethonClientWarper.handler(
    events.NewMessage(
        pattern=rf"^/chat_id({settings.telegram_bot_name})?$", incoming=True
    )
)
async def chat_id_handler(app: FastAPI, event: events.NewMessage.Event) -> None:
    """群组ID处理器
    发送当前群组的ID，需在群组中使用
    """
    if event.is_private:
        await safe_reply(event, "请在群组中使用此命令以获取群组ID。")
    else:
        await safe_reply(event, f"当前群组ID: `{event.chat_id}`")


async def _get_bot_self_id(tg_client: TelethonClientWarper) -> int | None:
    """获取并缓存 Bot 自身的 Telegram 用户 ID，避免每次入/退群重复发起 RPC。"""
    cached = getattr(tg_client, "_cached_me_id", None)
    if cached is not None:
        return cached
    me = await tg_client.client.get_me()
    me_id = getattr(me, "id", None)
    if me_id is not None:
        tg_client._cached_me_id = me_id
    return me_id


def _extract_action_user_ids(event: events.ChatAction.Event) -> list[int]:
    """从群成员变动事件中提取去重后的目标用户 ID 列表（兼容批量拉人）。"""
    users = getattr(event, "users", None) or []
    ids: list[int] = []
    for u in users:
        uid = getattr(u, "id", None)
        if isinstance(uid, int) and uid not in ids:
            ids.append(uid)
    if not ids and isinstance(event.user_id, int):
        ids.append(event.user_id)
    return ids


@TelethonClientWarper.handler(events.ChatAction(chats=settings.telegram_chat_id))
@provide_db_session
async def user_join_handler(
    app: FastAPI, event: events.ChatAction.Event, session: AsyncSession
) -> None:
    """群组成员变动处理器：处理新成员入群验证与成员退群/被踢清理。"""
    target_ids = _extract_action_user_ids(event)
    if not target_ids:
        return

    me_id = await _get_bot_self_id(app.state.telethon_client)
    admin_ids = app.state.admin_ids
    effective_ids = [uid for uid in target_ids if uid != me_id and uid not in admin_ids]
    if not effective_ids:
        return

    verification_enabled = (
        ConfigRepository.cache.get(ConfigRepository.KEY_ENABLE_VERIFICATION, "true")
        == "true"
    )

    if (event.user_joined or event.user_added) and verification_enabled:
        added_by_id = getattr(getattr(event, "added_by", None), "id", None)
        if event.user_added and added_by_id in admin_ids:
            logger.info(
                "用户 {} 由管理员 {} 邀请，已跳过验证流程。", effective_ids, added_by_id
            )
            return

        verification_service = VerificationService(app, session)
        for user_id in effective_ids:
            logger.info("用户 {} 加入", user_id)
            result = await verification_service.start_verification(user_id)
            if not result.success:
                continue
            extra_meta = getattr(result, "extra_data", None)
            timeout_seconds = (
                extra_meta.get("timeout_seconds", 300)
                if isinstance(extra_meta, dict)
                else 300
            )
            message = await safe_respond_keyboard(
                event, result.message, result.keyboard, timeout_seconds
            )
            if message and message.id:
                await verification_service.verification_repo.update_message_id(
                    user_id, message.id
                )

    if event.user_left or event.user_kicked:
        verification_service = VerificationService(app, session)
        user_service = UserService(app, session)
        client = getattr(getattr(app, "state", None), "telethon_client", None)
        for user_id in effective_ids:
            logger.info("用户 {} 离开", user_id)
            display_name = await resolve_telegram_display_name(client, user_id)
            challenge = await verification_service.verification_repo.get(user_id)
            if challenge:
                with contextlib.suppress(JobLookupError):
                    verification_service.scheduler.remove_job(
                        challenge.scheduler_job_id
                    )
                await verification_service.verification_repo.delete(user_id)

            (
                cleaned_servers,
                del_success,
                del_detail,
            ) = await cleanup_user_with_server_audit(session, user_id, user_service)
            try:
                await NotificationService(app).emit(
                    MemberLeftCleanupAuditPayload(
                        user_id=user_id,
                        user_name=display_name,
                        cleaned_servers=cleaned_servers,
                        success=del_success,
                        detail=del_detail,
                    ),
                    source_key=f"member_left:{user_id}",
                    session=session,
                )
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.warning("发射群成员退群清理审计通知失败: {}", exc)


@TelethonClientWarper.handler(events.CallbackQuery(pattern=b"verify_(\\d+)"))
@provide_db_session
async def verify_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """验证码处理器：校验通过后将群内入群验证提醒编辑为欢迎消息并清除验证/管理按钮。"""
    user_id: Any = event.sender_id
    answer = event.pattern_match.group(1).decode("utf-8")  # type: ignore

    verification_service = VerificationService(app, session)
    client: TelethonClientWarper = app.state.telethon_client
    result = await verification_service.process_verifocation_attempt(user_id, answer)

    await safe_respond(event, result.message)
    if (
        result.success
        and result.private_message
        and isinstance(result.private_message, int)
    ):
        # 取消验证超时提醒的自动删帖计时，保留编辑后的群组欢迎消息
        cancel_delayed_delete(settings.telegram_chat_id, result.private_message)
        extra_welcome = getattr(result, "extra_data", None)
        welcome_message = (
            extra_welcome
            if isinstance(extra_welcome, str) and extra_welcome.strip()
            else "🎉 欢迎新成员加入本群！已通过人机验证，可以在群组中发言了。"
        )
        try:
            await client.edit_message(
                settings.telegram_chat_id,
                result.private_message,
                welcome_message,
                clear_buttons=True,
            )
        except (
            errors.MessageIdInvalidError,
            errors.MessageNotModifiedError,
            errors.RPCError,
        ) as e:
            logger.warning("更新群组验证欢迎消息失败: {}", e)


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
    if not event.sender_id or not event.message or not event.message.text:
        return  # 忽略无发送者或无文本的消息

    if getattr(event, "out", False) or getattr(
        getattr(event, "sender", None), "bot", False
    ):
        return  # 忽略 Bot 自身或其它 Bot 发出的消息

    user_id = event.sender_id

    text = event.message.text.strip()
    if text.startswith("/"):
        return

    # 仅在总开关与群聊发言子开关均生效且非水贴关键词时累计积分；关闭发言积分时仍保留防刷屏警告检测
    chat_points_enabled = await ConfigRepository(session).is_points_feature_enabled(
        ConfigRepository.KEY_ENABLE_POINTS_CHAT
    )
    is_ignored_keyword = text in IGNORED_KEYWORDS
    count_score = chat_points_enabled and (not is_ignored_keyword)

    flood_state: MessageTrackingState = app.state.message_tracker
    antiflood_service = ScoreService(session, flood_state)
    flood_result = await antiflood_service.process_message(
        user_id, app.state.admin_ids, count_score=count_score
    )
    if flood_result:
        await safe_reply(event, flood_result.message)

    # 仅在模块启用或内存标记存在活跃游戏局时进入游戏热路径，避免关闭态下每条群消息查库或查显示名
    drop_state = get_or_create_chat_drop_state(app)
    if (
        drop_state.has_active_round
        or ConfigRepository.is_chat_drop_games_enabled_from_cache()
    ):
        client = getattr(getattr(app, "state", None), "telethon_client", None)
        sender = getattr(event, "sender", None)
        sender_name = getattr(sender, "first_name", None) or getattr(
            sender, "username", None
        )
        username = (
            str(sender_name).strip()
            if isinstance(sender_name, str) and sender_name.strip()
            else await resolve_telegram_display_name(client, user_id)
        )
        topic_id = extract_message_topic_id(event.message)
        game_feedback = await GameService(app, session).handle_group_message(
            user_id=user_id,
            username=username,
            text=text,
            topic_id=topic_id,
            is_ignored_keyword=is_ignored_keyword,
            is_flood_spam=bool(flood_result),
        )
        if game_feedback:
            await safe_reply(event, game_feedback, delete_after=10)


@TelethonClientWarper.handler(
    events.NewMessage(pattern=r"^/(\w+)(?:@(\w+))?$", incoming=True)
)
async def unknown_command_handler(app: FastAPI, event: events.NewMessage.Event) -> None:
    """未知命令处理器
    忽略 @ 其它 Bot 的指令；对其余未知或已禁用体系指令提示 /help 并安全清理消息
    """
    _, known_commands = _get_visible_help_lines_and_commands()
    try:
        command = event.pattern_match.group(1).lower()  # type: ignore
        target_bot = event.pattern_match.group(2)  # type: ignore
    except IndexError:
        logger.warning("unknown_command_handler 正则分组缺失")
        return

    # 明确 @ 了其他 Bot 时直接忽略，不回复也不尝试删除
    my_bot_name = (settings.telegram_bot_name or "").lstrip("@").lower()
    if target_bot and my_bot_name and target_bot.lower() != my_bot_name:
        return

    if command not in known_commands:
        await safe_reply(event, f"未知命令: /{command}. 使用 /help 获取帮助。")

    await asyncio.sleep(1)
    await safe_delete(event.message)

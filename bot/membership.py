"""群成员变动：入群申请、入群验证与退群清理。"""

import asyncio
import contextlib
from datetime import datetime, timedelta
from typing import Any

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import Button, errors, events, utils
from telethon.tl.types import (
    ChannelParticipantBanned,
    ChatInvitePublicJoinRequests,
    PeerChannel,
    UpdateBotChatInviteRequester,
    UpdateChannelParticipant,
)

from bot.decorators import provide_db_session, require_admin
from bot.utils import append_outcome
from core.config import get_settings
from core.telegram_manager import TelethonClientWarper, is_in_chat, is_muted
from repositories.config_repo import ConfigRepository
from services.alt_accounts import CALLBACK_PATTERN, AltAccountService
from services.app_links import user_card_url
from services.group_members import display_name_or_id
from services.notification_renderer import MemberLeftCleanupAuditPayload
from services.notification_service import emit_notification_safely
from services.user_service import UserService
from services.verification_service import (
    VerificationService,
    cleanup_user_with_server_audit,
)

settings = get_settings()

# 同一次变动的群内提示与成员状态更新，到达顺序不定，时间最多相差几秒
_NOTICE_WAIT_SECONDS = 2.0
_SAME_CHANGE = timedelta(seconds=5)
_MAX_REMEMBERED_NOTICES = 1000
# 最近由群内提示处理过的变动：{(用户 ID, 是否入群): 发生时间}
_handled_notices: dict[tuple[int, bool], datetime] = {}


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


def _remember_notice(
    user_ids: list[int], is_join: bool, happened_at: datetime | None
) -> None:
    """记下由群内提示处理的变动。"""
    if happened_at is None:
        return
    for user_id in user_ids:
        # 重新插入以保持先后顺序，超出上限时淘汰最早的记录
        _handled_notices.pop((user_id, is_join), None)
        _handled_notices[user_id, is_join] = happened_at
    while len(_handled_notices) > _MAX_REMEMBERED_NOTICES:
        del _handled_notices[next(iter(_handled_notices))]


async def _is_covered_by_notice(
    update: UpdateChannelParticipant, is_join: bool
) -> bool:
    """这次变动是否已由群内提示处理。

    Bot 是管理员时，同一次变动通常会收到两个事件：群内提示和成员状态更新。群组隐藏了成员或
    人数较多时可能只有后者，因此稍等片刻，确认没有群内提示后才处理。
    """

    def is_covered() -> bool:
        notice_at = _handled_notices.get((update.user_id, is_join))
        return (
            notice_at is not None
            and update.date is not None
            and update.date - notice_at <= _SAME_CHANGE
        )

    if not is_covered():
        await asyncio.sleep(_NOTICE_WAIT_SECONDS)
    return is_covered()


def _was_approved(update: Any) -> bool:
    """成员是否通过入群申请加入；申请由 Bot 验证后批准，或由管理员手动批准。"""
    invite = getattr(update, "invite", None)
    return isinstance(invite, ChatInvitePublicJoinRequests) or bool(
        getattr(invite, "request_needed", False)
    )


def _is_verification_enabled() -> bool:
    return ConfigRepository.is_on(ConfigRepository.KEY_ENABLE_VERIFICATION)


@TelethonClientWarper.handler(events.Raw(UpdateBotChatInviteRequester))
@provide_db_session
async def join_request_handler(
    app: FastAPI, update: UpdateBotChatInviteRequester, session: AsyncSession
) -> None:
    """入群申请处理器：弹出验证页面或私聊验证码，通过后自动批准。

    关闭入群验证，或申请加入的不是主群时，留给管理员审批。
    """
    if (
        utils.get_peer_id(update.peer) != settings.telegram_chat_id
        or not _is_verification_enabled()
    ):
        if update.query_id is not None:
            # 担任审核 Bot 时必须答复，否则申请者会一直等待
            await app.state.telethon_client.leave_join_request_to_admins(
                update.query_id
            )
        return
    logger.info("用户 {} 申请加入群组", update.user_id)
    await VerificationService(app, session).start_join_request(
        update.user_id, update.query_id
    )


@TelethonClientWarper.handler(events.ChatAction(chats=settings.telegram_chat_id))
@provide_db_session
async def user_join_handler(
    app: FastAPI, event: events.ChatAction.Event, session: AsyncSession
) -> None:
    """群内出现加入、离开或移出成员的提示。"""
    notice = getattr(event, "action_message", None)
    if notice is None:
        return  # 成员状态更新由 member_update_handler 处理
    is_join = bool(event.user_joined or event.user_added)
    if not is_join and not event.user_left and not event.user_kicked:
        return
    user_ids = _extract_action_user_ids(event)
    # 须在首次 await 之前登记，供同时到达的成员状态更新判断
    _remember_notice(user_ids, is_join, getattr(notice, "date", None))
    actor_id = getattr(notice, "sender_id", None)
    await _handle_change(
        app,
        session,
        user_ids,
        is_join=is_join,
        actor_id=actor_id,
        # 匿名管理员拉人时，操作者显示为群组本身
        is_approved=bool(event.user_added) and actor_id == settings.telegram_chat_id,
        # 一条提示包含多名成员时，不能因其中一人而删除
        notice_id=notice.id if len(user_ids) == 1 else None,
    )


def _is_main_group(update: UpdateChannelParticipant) -> bool:
    return (
        utils.get_peer_id(PeerChannel(update.channel_id)) == settings.telegram_chat_id
    )


@TelethonClientWarper.handler(events.Raw(UpdateChannelParticipant, func=_is_main_group))
@provide_db_session
async def member_update_handler(
    app: FastAPI, update: UpdateChannelParticipant, session: AsyncSession
) -> None:
    """成员状态更新，只有管理员 Bot 能收到。

    群组隐藏了成员或人数较多时没有群内提示，成员变动只能由此得知。
    """
    was_inside = is_in_chat(update.prev_participant)
    is_join = is_in_chat(update.new_participant)
    is_own_action = update.actor_id == await app.state.telethon_client.get_own_id()
    if was_inside == is_join:
        service = VerificationService(app, session)
        if not is_join:
            if isinstance(update.new_participant, ChannelParticipantBanned):
                await service.close_join_request(update.user_id)
        elif not is_own_action and not is_muted(update.new_participant):
            await service.accept_by_admin(update.user_id)
        return
    if await _is_covered_by_notice(update, is_join):
        return
    await _handle_change(
        app,
        session,
        [update.user_id],
        is_join=is_join,
        actor_id=update.actor_id,
        is_approved=_was_approved(update),
    )


async def _handle_change(
    app: FastAPI,
    session: AsyncSession,
    user_ids: list[int],
    *,
    is_join: bool,
    actor_id: int | None,
    is_approved: bool,
    notice_id: int | None = None,
) -> None:
    """处理一次加入或离开；管理员与 Bot 自身的变动不处理。"""
    me_id = await app.state.telethon_client.get_own_id()
    admin_ids = app.state.admin_ids
    if not is_join and actor_id == me_id:
        return  # Bot 移出成员时已自行清理
    is_exempt = is_approved or actor_id in {me_id, *admin_ids}
    for user_id in user_ids:
        if user_id == me_id or user_id in admin_ids:
            continue
        if is_join:
            await _handle_join(app, session, user_id, notice_id, is_exempt=is_exempt)
        else:
            await _handle_leave(app, session, user_id, notice_id)


async def _handle_join(
    app: FastAPI,
    session: AsyncSession,
    user_id: int,
    notice_id: int | None,
    *,
    is_exempt: bool,
) -> None:
    """对新成员开始入群验证；由管理员邀请，或入群申请已获批准的除外。"""
    verification_service = VerificationService(app, session)
    # 申请者可能在作答前就已由管理员处理，或以其他方式入群
    await verification_service.close_join_request(user_id)
    if is_exempt:
        logger.info("用户 {} 由管理员邀请或批准入群，已跳过验证。", user_id)
        return
    logger.info("用户 {} 加入", user_id)
    if not _is_verification_enabled():
        await verification_service.receive_newcomer(user_id)
        return
    result = await verification_service.start_verification(user_id, notice_id)
    if not result.success:
        return
    try:
        # 验证结束时由验证服务删除，不设定时删除
        message = await app.state.telethon_client.send_message(
            settings.telegram_chat_id, result.message, buttons=result.keyboard
        )
    except (errors.RPCError, ConnectionError, ValueError) as exc:
        logger.warning("发送入群验证提示失败: {}", exc)
        return
    await verification_service.remember_prompt(user_id, message.id)


async def _handle_leave(
    app: FastAPI, session: AsyncSession, user_id: int, notice_id: int | None
) -> None:
    """成员离群后取消验证，并清理其媒体账号。"""
    logger.info("用户 {} 离开", user_id)
    display_name = await display_name_or_id(app.state.telethon_client, user_id)
    await VerificationService(app, session).cancel_verification(user_id, notice_id)
    cleaned_servers, success, detail = await cleanup_user_with_server_audit(
        session, user_id, UserService(app, session)
    )
    await emit_notification_safely(
        app,
        MemberLeftCleanupAuditPayload(
            user_id=user_id,
            user_name=display_name,
            cleaned_servers=cleaned_servers,
            success=success,
            detail=detail,
        ),
        source_key=f"member_left:{user_id}",
        session=session,
    )


@TelethonClientWarper.handler(
    events.CallbackQuery(pattern=rb"^join_(pass|deny|ban)_(\d{1,19})$")
)
@provide_db_session
@require_admin
async def join_review_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """管理员代替验证，决定是否让待验证者通过。"""
    action, raw_id = (part.decode() for part in event.pattern_match.groups())  # type: ignore
    user_id = int(raw_id)
    # 只有群内的验证提示需要在验证结束后删除，通知中的消息编号与群内无关
    is_prompt = event.chat_id == settings.telegram_chat_id
    prompt_id = event.message_id if is_prompt else None
    service = VerificationService(app, session)
    if action == "pass":
        result = await service.approve_by_admin(user_id, prompt_id)
    else:
        result = await service.reject_verification(
            user_id, is_ban=action == "ban", prompt_id=prompt_id
        )
    await event.answer(result.message, alert=not result.success)
    if is_prompt:
        return
    operator = await display_name_or_id(app.state.telethon_client, event.sender_id or 0)
    if await service.is_pending(user_id):
        return  # 没有处理成功，保留按钮以便重试
    await append_outcome(event, f"{operator}: {result.message}")


@TelethonClientWarper.handler(events.CallbackQuery(pattern=rb"^sus_mute_(\d{1,19})$"))
@provide_db_session
@require_admin
async def suspicious_mute_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """可疑行为提醒-禁言按钮。"""
    user_id = int(event.pattern_match.group(1))  # type: ignore[union-attr]
    client: TelethonClientWarper = app.state.telethon_client
    name = await display_name_or_id(client, user_id)
    try:
        await VerificationService.mute_member(session, client, user_id)
    except (errors.RPCError, ConnectionError, ValueError) as exc:
        logger.warning("禁言用户 {} 失败: {}", user_id, exc)
        await event.answer(f"没能禁言 {name}，对方可能已退群或是群管理员。", alert=True)
        return
    message = f"已禁言 {name}，可以在 Telegram 的群成员管理中解除。"
    await event.answer(message)
    operator = await display_name_or_id(client, event.sender_id or 0)
    buttons = (
        [[Button.url("👤 查看用户卡片", url)]]
        if (url := user_card_url(user_id))
        else None
    )
    await append_outcome(event, f"{operator}: {message}", buttons=buttons)


@TelethonClientWarper.handler(events.CallbackQuery(pattern=CALLBACK_PATTERN))
@provide_db_session
@require_admin
async def alt_account_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """大小号提醒-处理按钮：停用媒体账号、移出群组，或标为不是小号。"""
    action, alert_id, user_id = event.pattern_match.groups()  # type: ignore[union-attr]
    operator = await display_name_or_id(app.state.telethon_client, event.sender_id or 0)
    result, buttons = await AltAccountService(app, session).handle(
        action.decode(), int(alert_id), int(user_id or 0), operator
    )
    # 停用多个账号可能超过 Telegram 等待应答的时间，结果仍会写进提醒
    with contextlib.suppress(errors.RPCError):
        await event.answer(result.message[:190], alert=not result.success)
    await append_outcome(
        event,
        f"{operator}: {result.message}" if result.success else "",
        buttons=buttons,
    )

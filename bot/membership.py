"""群成员变动：入群申请、入群验证与退群清理。"""

import asyncio
from datetime import datetime, timedelta
from typing import Any

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import events, utils
from telethon.tl.types import (
    ChannelParticipantBanned,
    ChatInvitePublicJoinRequests,
    UpdateBotChatInviteRequester,
    UpdateChannelParticipant,
)

from bot.decorators import provide_db_session
from bot.utils import safe_respond_keyboard
from core.config import get_settings
from core.telegram_manager import TelethonClientWarper
from repositories.config_repo import ConfigRepository
from services.notification_renderer import MemberLeftCleanupAuditPayload
from services.notification_service import emit_notification_safely
from services.score_service import resolve_telegram_display_name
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


def _actor_id(event: events.ChatAction.Event) -> int | None:
    """返回拉人、批准入群或移出成员的操作者。"""
    update = getattr(event, "original_update", None)
    if isinstance(update, UpdateChannelParticipant):
        return update.actor_id
    return getattr(getattr(event, "action_message", None), "sender_id", None)


def _was_approved(update: Any) -> bool:
    """成员是否通过入群申请加入；申请由 Bot 验证后批准，或由管理员手动批准。"""
    invite = getattr(update, "invite", None)
    return isinstance(invite, ChatInvitePublicJoinRequests) or bool(
        getattr(invite, "request_needed", False)
    )


def _is_verification_enabled() -> bool:
    return (
        ConfigRepository.cache.get(ConfigRepository.KEY_ENABLE_VERIFICATION, "true")
        == "true"
    )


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
    """群组成员变动处理器：处理新成员入群验证与成员退群/被踢清理。"""
    is_join = event.user_joined or event.user_added
    if not is_join and not event.user_left and not event.user_kicked:
        return
    target_ids = _extract_action_user_ids(event)
    if not target_ids:
        return

    update = getattr(event, "original_update", None)
    notice = getattr(event, "action_message", None)
    if notice is not None:
        # 须在首次 await 之前登记，供同时到达的成员状态更新判断
        _remember_notice(target_ids, is_join, getattr(notice, "date", None))

    me_id = await app.state.telethon_client.get_own_id()
    admin_ids = app.state.admin_ids
    effective_ids = [uid for uid in target_ids if uid != me_id and uid not in admin_ids]
    if not effective_ids:
        return
    actor_id = _actor_id(event)
    if not is_join and actor_id == me_id:
        return  # Bot 移出成员时已自行清理
    if isinstance(update, UpdateChannelParticipant) and await _is_covered_by_notice(
        update, is_join
    ):
        return

    if is_join:
        await _handle_join(app, event, session, effective_ids, actor_id, me_id)
    else:
        await _handle_leave(app, event, session, effective_ids)


def _single_notice_id(event: events.ChatAction.Event) -> int | None:
    """返回群内提示的 ID；一条提示包含多名成员时不能因其中一人而删除。"""
    notice = getattr(event, "action_message", None)
    if notice is None or len(_extract_action_user_ids(event)) != 1:
        return None
    return notice.id


async def _handle_join(
    app: FastAPI,
    event: events.ChatAction.Event,
    session: AsyncSession,
    user_ids: list[int],
    actor_id: int | None,
    me_id: int | None,
) -> None:
    """对新成员开始入群验证；由管理员邀请，或入群申请已获批准的除外。"""
    verification_service = VerificationService(app, session)
    update = getattr(event, "original_update", None)
    # 封禁不在群内的用户，也会产生成员状态更新
    is_ban = isinstance(
        getattr(update, "new_participant", None), ChannelParticipantBanned
    )
    is_exempt = (
        is_ban or _was_approved(update) or actor_id in {me_id, *app.state.admin_ids}
    )
    for user_id in user_ids:
        # 申请者可能在作答前就已由管理员处理，或以其他方式入群
        await verification_service.close_join_request(user_id)
        if is_exempt:
            logger.info("用户 {} 由管理员 {} 处理，已跳过验证。", user_id, actor_id)
            continue
        if not _is_verification_enabled():
            continue
        logger.info("用户 {} 加入", user_id)
        result = await verification_service.start_verification(
            user_id, _single_notice_id(event)
        )
        if not result.success:
            continue
        # 验证结束时由验证服务删除，不设定时删除
        message = await safe_respond_keyboard(
            event, result.message, result.keyboard, delete_after=None
        )
        if message and message.id:
            await verification_service.remember_prompt(user_id, message.id)


async def _handle_leave(
    app: FastAPI,
    event: events.ChatAction.Event,
    session: AsyncSession,
    user_ids: list[int],
) -> None:
    """成员离群后取消验证，并清理其媒体账号。"""
    verification_service = VerificationService(app, session)
    user_service = UserService(app, session)
    client = getattr(getattr(app, "state", None), "telethon_client", None)
    for user_id in user_ids:
        logger.info("用户 {} 离开", user_id)
        display_name = await resolve_telegram_display_name(client, user_id)
        await verification_service.cancel_verification(
            user_id, _single_notice_id(event)
        )

        (
            cleaned_servers,
            del_success,
            del_detail,
        ) = await cleanup_user_with_server_audit(session, user_id, user_service)
        await emit_notification_safely(
            app,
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

import base64

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import events
from telethon.errors import RPCError
from telethon.extensions import html as telethon_html

from bot.decorators import provide_db_session, require_admin
from bot.utils import safe_delete
from core.config import get_settings
from core.telegram_manager import TelethonClientWarper
from core.telegram_message import TelegramMessage
from services.login_alert_service import CALLBACK_PATTERN, LoginAlertService
from services.media_issue_service import MediaIssueService
from services.request_service import RequestService
from services.user_service import UserService

settings = get_settings()


@TelethonClientWarper.handler(events.CallbackQuery(data=b"req_cancel"))
async def request_cancel_handler(
    app: FastAPI, event: events.CallbackQuery.Event
) -> None:
    """求片-取消处理器"""
    await safe_delete(event)


@TelethonClientWarper.handler(events.CallbackQuery(pattern=b"^issue_(ok|no)_(\\d+)$"))
@provide_db_session
@require_admin
async def media_issue_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """片源报错-处理按钮：已修复或不处理"""
    action, issue_id = event.pattern_match.groups()  # type: ignore
    result = await MediaIssueService(app, session).handle(
        int(issue_id),
        status="resolved" if action == b"ok" else "declined",
        operator_id=event.sender_id,  # type: ignore
    )
    await event.answer(result.message, alert=not result.success)


@TelethonClientWarper.handler(events.CallbackQuery(pattern=CALLBACK_PATTERN))
@provide_db_session
@require_admin
async def login_alert_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """登录告警-处理按钮：解除锁定、停用或恢复媒体账号"""
    action, server_id, media_id = (
        part.decode()
        for part in event.pattern_match.groups()  # type: ignore
    )
    operator = await UserService(app, session).resolve_user_display_name(
        event.sender_id, fallback="管理员"
    )
    outcome = await LoginAlertService(app, session).handle(
        action, int(server_id), media_id, operator
    )
    await event.answer(outcome.result.message, alert=not outcome.result.success)
    if outcome.keep_message:
        return
    message = await event.get_message()
    if message is None:
        return
    # 按原有排版重新输出再追加结果，避免告警中的设备名等内容被当作标记解析
    text = telethon_html.unparse(message.message, message.entities or [])
    if outcome.result.success:
        text += TelegramMessage.render_html(
            t"\n\n🛠️ {operator}: {outcome.result.message}"
        )
    try:
        await event.edit(
            text, parse_mode="html", buttons=outcome.buttons, link_preview=False
        )
    except RPCError as exc:
        # 操作已经完成，只是告警未能更新
        logger.warning("更新登录告警失败: {}", exc)


@TelethonClientWarper.handler(events.CallbackQuery(pattern=b"^req_ap_(\\d+)$"))
@provide_db_session
@require_admin
async def request_approve_by_id_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """求片-按请求 ID 批准处理器"""
    request_id = int(event.pattern_match.group(1).decode("utf-8"))  # type: ignore
    sender = await event.get_sender()
    approver_name = (
        getattr(sender, "first_name", None)
        or getattr(sender, "username", None)
        or "管理员"
    )

    request_service = RequestService(app, session)
    await event.answer("正在处理审批...", alert=False)

    pre_req = await request_service.request_repo.get_by_id(request_id)
    was_pending_with_topic = bool(
        pre_req and pre_req.status == "pending" and pre_req.topic_message_id
    )
    result = await request_service.handle_approval_by_request_id(
        request_id, approver_name=approver_name
    )

    post_req = await request_service.request_repo.get_by_id(request_id)
    if was_pending_with_topic and post_req and post_req.status != "pending":
        # RequestService 已同步更新全部审核卡片（含失败原因）并移除按钮
        return
    if not result.success and await request_service.refresh_review_cards(request_id):
        # 其他管理员已处理，此卡片当时未能更新
        return

    msg = await event.get_message()
    original_text = msg.text if msg else ""
    if result.success:
        new_text = original_text + TelegramMessage.render_markdown(
            t"\n\n✅ **已批准**: {result.message:raw}"
        )
        await event.edit(new_text, buttons=None)
    elif post_req is None or post_req.status != "pending":
        # 请求已删除或不再处于 pending（例如失败释分、已撤销或已超时），移除操作按钮避免误点
        await event.edit(
            original_text
            + TelegramMessage.render_markdown(t"\n\n⚠️ **{result.message:raw}**"),
            buttons=None,
        )
    else:
        # 回调只能应答一次，进度提示已占用，失败原因改为回复消息
        await event.reply(result.message)


@TelethonClientWarper.handler(
    events.CallbackQuery(pattern=b"^req_ap_(\\d+)_([^_]+)_(\\d+)")
)
@provide_db_session
@require_admin
async def request_approve_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """求片-批准处理器（兼容旧版回调格式）"""
    media_server_id = int(event.pattern_match.group(1).decode("utf-8"))  # type: ignore
    library_name_base64 = event.pattern_match.group(2).decode("utf-8")  # type: ignore
    media_id = int(event.pattern_match.group(3).decode("utf-8"))  # type: ignore

    library_name = base64.b64decode(library_name_base64.encode("utf-8")).decode("utf-8")

    request_service = RequestService(app, session)
    # Give admin immediate feedback
    await event.answer("正在添加中...", alert=False)

    result = await request_service.handle_approval(
        media_server_id, library_name, media_id
    )

    if result.success:
        # Edit the message to show approved status and remove buttons
        original_text = (await event.get_message()).text  # type: ignore
        new_text = original_text + TelegramMessage.render_markdown(
            t"\n\n✅ **已批准**: {result.message:raw}"
        )
        await event.edit(new_text, buttons=None)
    else:
        await event.reply(result.message)


@TelethonClientWarper.handler(events.CallbackQuery(pattern=b"^req_deny_(\\d+)$"))
@provide_db_session
@require_admin
async def request_deny_handler(
    app: FastAPI, event: events.CallbackQuery.Event, session: AsyncSession
) -> None:
    """求片-拒绝处理器"""
    target_id = int(event.pattern_match.group(1).decode("utf-8"))  # type: ignore
    sender = await event.get_sender()
    approver_name = (
        getattr(sender, "first_name", None)
        or getattr(sender, "username", None)
        or "管理员"
    )

    request_service = RequestService(app, session)
    req = await request_service.request_repo.get_by_id(target_id)
    msg = await event.get_message()
    original_text = msg.text if msg else ""

    if not req:
        # 兼容旧版 req_deny_{user_id} 回调格式
        await event.edit(original_text + "\n\n❌ **已拒绝**", buttons=None)
        return

    was_pending_with_topic = bool(req.status == "pending" and req.topic_message_id)
    result = await request_service.handle_rejection(
        target_id, approver_name=approver_name
    )
    latest = await request_service.request_repo.get_by_id(target_id)
    if was_pending_with_topic and latest and latest.status != "pending":
        if not result.success:
            await event.answer(result.message, alert=True)
        return

    if result.success:
        await event.edit(
            original_text
            + TelegramMessage.render_markdown(
                t"\n\n❌ **已拒绝**: {result.message:raw}"
            ),
            buttons=None,
        )
    else:
        await event.answer(result.message, alert=True)
        if await request_service.refresh_review_cards(target_id):
            return
        if latest and latest.status != "pending":
            await event.edit(
                original_text
                + TelegramMessage.render_markdown(t"\n\n⚠️ **{result.message:raw}**"),
                buttons=None,
            )

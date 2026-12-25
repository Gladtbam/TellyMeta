import asyncio
import contextlib
import contextvars
from datetime import timedelta
from random import randint, sample
from typing import Any

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telethon import Button, errors

from core.app_context import get_current_app
from core.config import get_settings
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from core.telegram_message import TelegramMessage
from core.time_utils import utc_now
from repositories.config_repo import ConfigRepository
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from repositories.verification_repo import VerificationMessages, VerificationRepository
from services.captcha import generate_captcha
from services.notification_renderer import VerificationRejectAuditPayload
from services.notification_service import emit_notification_safely
from services.result import Result
from services.score_service import resolve_telegram_display_name
from services.user_service import UserService

settings = get_settings()
KICK_TASK_SEMAPHORE = asyncio.Semaphore(3)  # 限制同时踢人任务的数量
_RETRY_SECONDS = 600
# 稍后重试可能成功的 Telegram 故障
_TRANSIENT_ERRORS = (
    errors.FloodError,
    errors.ServerError,
    errors.TimedOutError,
    ConnectionError,
)
# 通过上下文变量透传验证踢出原因，避免改动既有定时调用或单测对 kick_unverified_user(user_id) 的参数契约
_verification_reject_reason_var: contextvars.ContextVar[str | None] = (
    contextvars.ContextVar("verification_reject_reason", default=None)
)


async def _remove_messages(
    client: TelethonClientWarper, chat_id: int | str, *message_ids: int | None
) -> bool:
    """删除消息；失败只影响整洁，不会中断验证流程。

    Returns:
        因 Telegram 暂时性故障未能删除、值得重试时返回 ``False``。
    """
    existing = [message_id for message_id in message_ids if message_id is not None]
    if not existing:
        return True
    try:
        await client.delete_messages(chat_id, existing)
    except (errors.RPCError, ConnectionError, ValueError) as exc:
        logger.warning("删除 {} 中的验证消息 {} 失败: {}", chat_id, existing, exc)
        return not isinstance(exc, _TRANSIENT_ERRORS)
    return True


def _schedule_welcome_removal(
    scheduler: AsyncIOScheduler, message_id: int, delay: timedelta
) -> None:
    """登记欢迎消息的删除时间；任务会保存，程序重启后仍会执行。"""
    scheduler.add_job(
        remove_welcome_message,
        "date",
        run_date=utc_now() + delay,
        args=[message_id],
        id=f"welcome_{message_id}",
        replace_existing=True,
        misfire_grace_time=None,
    )


async def remove_welcome_message(message_id: int) -> None:
    """删除群内的欢迎消息，Telegram 暂时不可用时稍后重试。"""
    app = get_current_app()
    if not await _remove_messages(
        app.state.telethon_client, settings.telegram_chat_id, message_id
    ):
        _schedule_welcome_removal(
            app.state.scheduler, message_id, timedelta(seconds=_RETRY_SECONDS)
        )


async def cleanup_user_with_server_audit(
    session: AsyncSession,
    user_id: int,
    user_service: Any,
) -> tuple[tuple[str, ...], bool, str]:
    """执行成员全量删号，并返回已清理服务器名称列表、清理成功标记及详情文本。

    Args:
        session: 当前异步数据库会话。
        user_id: 待清理的 Telegram 用户 ID。
        user_service: 由调用方构造的 ``UserService`` 实例（兼容模块级单测打桩）。

    Returns:
        ``(cleaned_servers, success, detail)`` 三元组。
    """
    media_repo = MediaRepository(session)
    server_repo = ServerRepository(session)
    before_accounts = list(await media_repo.get_all_by_id(user_id))
    before_servers: list[tuple[int, str]] = []
    seen_sids: set[int] = set()
    for mu in before_accounts:
        sid = int(mu.server_id)
        if sid in seen_sids:
            continue
        seen_sids.add(sid)
        srv = await server_repo.get_by_id(sid)
        before_servers.append((sid, srv.name if srv is not None else f"Server {sid}"))

    delete_res = await user_service.delete_account(user_id, "both")
    success = bool(getattr(delete_res, "success", True))
    detail = str(getattr(delete_res, "message", "") or "").strip()

    after_accounts = list(await media_repo.get_all_by_id(user_id))
    remaining_sids = {int(mu.server_id) for mu in after_accounts}
    cleaned_servers = tuple(
        name for sid, name in before_servers if sid not in remaining_sids
    )
    return cleaned_servers, success, detail


def _format_cleaned_accounts_summary(
    cleaned_servers: tuple[str, ...],
    success: bool,
    detail: str,
) -> str:
    """将清理结果格式化为 ``VerificationRejectAuditPayload`` 使用的单行账号清理摘要。"""
    if cleaned_servers and not success:
        base = f"已清理 {', '.join(cleaned_servers)}（部分失败）"
        return f"{base}: {detail}" if detail else base
    if cleaned_servers:
        return ", ".join(cleaned_servers)
    if not success and detail:
        return detail
    return ""


class VerificationService:
    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.client: TelethonClientWarper = app.state.telethon_client
        self.scheduler: AsyncIOScheduler = app.state.scheduler
        self.config_repo = ConfigRepository(session)
        self.verification_repo = VerificationRepository(session)

    async def start_verification(
        self, user_id: int, join_message_id: int | None = None
    ) -> Result:
        """开始对新用户进行人机验证。

        Args:
            user_id: 新成员的 Telegram ID。
            join_message_id: Telegram 的入群提示，成员未通过验证时一并删除。
        """

        url = f"https://t.me/{settings.telegram_bot_name.lstrip('@')}"
        user_name = await self.client.get_user_name(user_id)
        if not user_name:
            logger.info("非法用户名用户 {} 试图加入群组，拒绝验证。", user_id)
            notice_id = await self.client.kick_participant(user_id)
            await self._remove_from_group(join_message_id, notice_id)
            return Result(success=False, message="")
        if await self._is_muted_by_admin(user_id):
            # 通过验证会解除全部限制，已被管理员禁言的成员不能借重新入群恢复发言
            logger.info("用户 {} 已被管理员禁言，重新入群后保持禁言。", user_id)
            return Result(success=False, message="")
        policy_cfg = await self.config_repo.get_policy_config()
        timeout_minutes = policy_cfg["verification_timeout_minutes"]
        welcome_message = TelegramMessage.render_markdown(t"""\
            欢迎新成员 [{user_name}](tg://user?id={user_id})！

            请在 **{timeout_minutes} 分钟内私聊我** 点击开始并完成人机验证，否则您将会被移出群组。
        """)
        # buttons = [Button.url("➡️ 前往验证", url)]
        keyboard = [
            [Button.url("➡️ 前往验证", url)],
            [
                Button.inline("⛔ 踢出", f"kick_{user_id}".encode()),
                Button.inline("🚫 封禁", f"ban_{user_id}".encode()),
            ],
        ]

        kick_time = utc_now() + timedelta(minutes=timeout_minutes)
        job = self.scheduler.add_job(
            kick_unverified_user,
            "date",
            run_date=kick_time,
            args=[user_id],
            id=f"kick_{user_id}",
            replace_existing=True,
            misfire_grace_time=None,
        )

        # 未收到离群事件时，重新入群的成员可能还留有上一次的验证
        stale = await self.verification_repo.delete(user_id)
        await self.verification_repo.create(
            user_id, job.id, VerificationMessages(join_id=join_message_id)
        )

        try:
            await self.client.ban_user(user_id)  # 先禁言，防止其在验证前发送消息
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            # 仍需发出验证提示，否则成员会在不知情时因超时被移出
            logger.error("禁言待验证用户 {} 失败: {}", user_id, exc)
        if stale is not None:
            await self._remove_prompts(user_id, stale)
        return Result(success=True, message=welcome_message, keyboard=keyboard)

    async def _remove_from_group(self, *message_ids: int | None) -> None:
        """删除群内消息。"""
        await _remove_messages(self.client, settings.telegram_chat_id, *message_ids)

    async def _remove_prompts(
        self, user_id: int, messages: VerificationMessages
    ) -> None:
        """删除 Bot 发出的群内验证提示与私聊验证码。"""
        await self._remove_from_group(messages.prompt_id)
        await _remove_messages(self.client, user_id, messages.captcha_id)

    async def remove_traces(
        self, user_id: int, messages: VerificationMessages, notice_id: int | None = None
    ) -> None:
        """清理未通过验证的成员留下的全部消息。

        Args:
            user_id: 成员的 Telegram ID。
            messages: 该成员的验证消息。
            notice_id: Telegram 的离群或移出提示。
        """
        await self._remove_prompts(user_id, messages)
        # 与 Bot 自己的消息分开：缺少删除他人消息的权限时，整次删除都会失败
        await self._remove_from_group(messages.join_id, notice_id)

    async def remember_prompt(self, user_id: int, message_id: int) -> None:
        """记下群内验证提示，以便验证结束时清理。"""
        await self._remove_from_group(
            await self.verification_repo.set_prompt(user_id, message_id)
        )

    async def remember_captcha(self, user_id: int, message_id: int) -> None:
        """记下私聊验证码，并删除此前重复发送的验证码。"""
        await _remove_messages(
            self.client,
            user_id,
            await self.verification_repo.set_captcha(user_id, message_id),
        )

    async def cancel_verification(
        self, user_id: int, notice_id: int | None = None
    ) -> None:
        """成员在验证完成前离群时，取消超时任务并清理消息。"""
        challenge = await self.verification_repo.get(user_id)
        if challenge is None:
            return
        with contextlib.suppress(JobLookupError):
            self.scheduler.remove_job(challenge.scheduler_job_id)
        messages = await self.verification_repo.delete(user_id)
        if messages is not None:
            await self.remove_traces(user_id, messages, notice_id)

    @staticmethod
    async def mute_member(
        session: AsyncSession, client: TelethonClientWarper, user_id: int
    ) -> None:
        """由管理员禁言成员，并记录下来以便其重新入群后维持禁言。"""
        await VerificationRepository(session).mark_muted(user_id)
        await client.ban_user(user_id)

    async def _is_muted_by_admin(self, user_id: int) -> bool:
        """成员当前是否被管理员禁言；Bot 在入群验证时施加的临时禁言不算。

        以 Telegram 中的实际状态为准：管理员可能已在 Telegram 中解除禁言，或直接在 Telegram 中禁言。
        """
        is_marked = await self.verification_repo.is_marked_muted(user_id)
        try:
            source = await self.client.get_mute_source(user_id)
        except (errors.RPCError, ConnectionError, TimeoutError, ValueError) as exc:
            logger.warning("无法读取用户 {} 的禁言状态: {}", user_id, exc)
            return is_marked
        if source is None and is_marked:
            await self.verification_repo.clear_muted(user_id)
        return source == "admin" or (source == "bot" and is_marked)

    async def _welcome(self, user_id: int, prompt_id: int) -> None:
        """把群内验证提示改为欢迎消息，并按设置安排删除。"""
        try:
            await self.client.edit_message(
                settings.telegram_chat_id,
                prompt_id,
                await self._build_group_welcome_message(user_id),
                clear_buttons=True,
            )
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            # 不能留下仍带有踢出、封禁按钮的验证提示
            logger.warning("更新群组验证欢迎消息失败: {}", exc)
            keep_minutes = 0
        else:
            policy_cfg = await self.config_repo.get_policy_config()
            keep_minutes = policy_cfg["welcome_message_keep_minutes"]
            if keep_minutes == 0:
                return
        _schedule_welcome_removal(
            self.scheduler, prompt_id, timedelta(minutes=keep_minutes)
        )

    async def _build_group_welcome_message(self, user_id: int) -> str:
        """构造新成员通过入群验证后的群组欢迎文案。

        Args:
            user_id: 已通过人机验证的用户 Telegram ID。

        Returns:
            渲染后的 Markdown 欢迎文案（包含成员可点击提及链接）。
        """
        user_name: str | bool | None = None
        with contextlib.suppress(errors.RPCError, ValueError):
            user_name = await self.client.get_user_name(user_id)
        display_name = str(user_name) if user_name else str(user_id)
        return TelegramMessage.render_markdown(t"""\
            🎉 欢迎新成员 [{display_name}](tg://user?id={user_id}) 加入本群！

            已通过人机验证，可以在群组中发言了。
        """)

    async def create_get_challenge_details(self, user_id: int):
        """生成验证码并返回说明文字、图片和选项按钮"""
        challenge = await self.verification_repo.get(user_id)
        if not challenge:
            return None

        if challenge.captcha_answer is None:
            correct_answer, image_data = generate_captcha()
            await self.verification_repo.update_answer(user_id, correct_answer)
        else:
            # 重复点击开始时答案不变，否则点选上一张图片的正确答案会被移出群组
            correct_answer, image_data = generate_captcha(int(challenge.captcha_answer))

        options = {int(correct_answer)}
        while len(options) < 4:
            offset = randint(-10, 10)
            if offset == 0:
                continue
            options.add(int(correct_answer) + offset)

        shuffled_options = sample(list(options), len(options))

        buttons = [
            Button.inline(str(opt), b"verify_" + str(opt).encode())
            for opt in shuffled_options
        ]
        keyboard = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        policy_cfg = await self.config_repo.get_policy_config()
        timeout_minutes = policy_cfg["verification_timeout_minutes"]
        caption = f"欢迎！请在入群后 **{timeout_minutes} 分钟内**选择下方正确答案："
        return caption, image_data, keyboard

    async def process_verifocation_attempt(
        self, user_id: int, answer: str, captcha_id: int | None = None
    ) -> Result:
        """处理用户的验证码答案，验证通过后解除禁言，并清理本次验证的消息。

        Args:
            user_id: 作答用户的 Telegram ID。
            answer: 用户选择的答案。
            captcha_id: 用户点击的验证码消息，验证记录已不存在时删除它。
        """
        challenge = await self.verification_repo.get(user_id)
        if not challenge:
            await _remove_messages(self.client, user_id, captcha_id)
            return Result(
                success=False,
                message="未找到您的验证记录，可能已过期。请重新加入群组以获取新的验证机会。",
            )

        job_id = challenge.scheduler_job_id
        correct_answer = challenge.captcha_answer
        # 先于答案检查：移出群组会解除全部限制，故意答错后重新入群就能绕过禁言
        if await self._is_muted_by_admin(user_id):
            # 等待验证期间被管理员禁言
            messages = await self.verification_repo.delete(user_id)
            with contextlib.suppress(JobLookupError):
                self.scheduler.remove_job(job_id)
            if messages is not None:
                await self._remove_prompts(user_id, messages)
            return Result(
                success=False, message="您已被管理员禁言，如有疑问请联系管理员。"
            )

        if correct_answer != answer:
            with contextlib.suppress(JobLookupError):
                self.scheduler.remove_job(job_id)
            token = _verification_reject_reason_var.set("入群验证答案错误")
            try:
                await kick_unverified_user(user_id)
            finally:
                _verification_reject_reason_var.reset(token)
            return Result(success=False, message="验证码错误，请重新加入群组重试。")

        # 以删除记录抢占处理权，与超时移出任务互斥
        messages = await self.verification_repo.delete(user_id)
        if messages is None:
            return Result(success=False, message="验证已超时，请重新加入群组重试。")
        try:
            await self.client.unban_user(user_id)
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            # 恢复记录并保留超时任务，用户可再次点选答案重试
            logger.error("用户 {} 验证通过但解除禁言失败: {}", user_id, exc)
            await self.verification_repo.create(user_id, job_id, messages, answer)
            return Result(
                success=False,
                message="验证通过，但解除禁言失败，请稍后再次点击答案重试。",
            )
        with contextlib.suppress(JobLookupError):
            self.scheduler.remove_job(job_id)

        await _remove_messages(self.client, user_id, messages.captcha_id)
        if messages.prompt_id is not None:
            await self._welcome(user_id, messages.prompt_id)
        return Result(success=True, message="验证成功！您现在可以在群组中发言了。")

    async def reject_verification(
        self, user_id: int, is_ban: bool = False, prompt_id: int | None = None
    ) -> Result:
        """拒绝用户的验证请求并将其移出群组。

        Args:
            user_id: 待验证成员的 Telegram ID。
            is_ban: 是否同时禁止其再次加入。
            prompt_id: 管理员点击的群内验证提示，验证记录已不存在时删除它。

        Returns:
            以纯文本描述的操作结果，用于按钮的弹出提示。
        """
        user_name = await self.client.get_user_name(user_id) or user_id
        challenge = await self.verification_repo.get(user_id)
        if not challenge:
            await self._remove_from_group(prompt_id)
            return Result(
                success=False, message=f"{user_name} 的验证已结束，无法再操作。"
            )
        reject_reason = (
            "管理员拒绝入群验证（封禁）" if is_ban else "管理员拒绝入群验证（踢出）"
        )
        # 先移除超时任务：移出失败时会以相同 ID 登记重试任务
        with contextlib.suppress(JobLookupError):
            self.scheduler.remove_job(challenge.scheduler_job_id)
        token = _verification_reject_reason_var.set(reject_reason)
        try:
            is_removed = await kick_unverified_user(user_id, is_ban=is_ban)
        finally:
            _verification_reject_reason_var.reset(token)
        if not is_removed:
            return Result(
                success=False,
                message=f"暂时无法移出 {user_name}，稍后会自动重试。",
            )

        action = "移出群组并封禁" if is_ban else "移出群组"
        return Result(success=True, message=f"已将 {user_name} {action}。")


async def kick_unverified_user(user_id: int, is_ban: bool = False) -> bool:
    """将未通过验证的用户移出群组、清理关联账号并发射入群验证清理审计通知。

    Returns:
        因 Telegram 暂时性故障未能移出、已安排重试时返回 ``False``。
    """
    app = get_current_app()

    session_factory: async_sessionmaker[AsyncSession] = async_session
    client: TelethonClientWarper = app.state.telethon_client
    reject_reason = _verification_reject_reason_var.get() or "入群验证超时"
    display_name = await resolve_telegram_display_name(client, user_id)

    async with KICK_TASK_SEMAPHORE, session_factory() as session:
        service = VerificationService(app, session)
        # 以删除待验证记录作为执行凭据：等待期间用户可能已通过验证，此时不得再移出或删号
        messages = await service.verification_repo.delete(user_id)
        if messages is None:
            logger.info("用户 {} 已无待验证记录，跳过移出。", user_id)
            return True
        is_timeout = _verification_reject_reason_var.get() is None and not is_ban
        if is_timeout and await service._is_muted_by_admin(user_id):
            # 移出群组会解除管理员的禁言；保持禁言即可，不必移出
            logger.info("用户 {} 已被管理员禁言，验证超时后不移出。", user_id)
            await service._remove_prompts(user_id, messages)
            return True
        notice_id: int | None = None
        try:
            if is_ban:
                notice_id = await client.kick_and_ban_participant(user_id)
            else:
                notice_id = await client.kick_participant(user_id)
        except _TRANSIENT_ERRORS as e:
            # 暂时性故障：保留验证记录并稍后重试，否则成员会一直处于禁言状态
            delay = max(_RETRY_SECONDS, getattr(e, "seconds", 0))
            logger.warning("移出未验证用户 {} 失败，{} 秒后重试: {}", user_id, delay, e)
            app.state.scheduler.add_job(
                kick_unverified_user,
                "date",
                run_date=utc_now() + timedelta(seconds=delay),
                args=[user_id, is_ban],
                id=f"kick_{user_id}",
                replace_existing=True,
                misfire_grace_time=None,
            )
            await service.verification_repo.create(user_id, f"kick_{user_id}", messages)
            return False
        except (errors.RPCError, ValueError) as e:
            logger.warning("移出未验证用户 {} 失败: {}", user_id, e)

        await service.remove_traces(user_id, messages, notice_id)
        if is_timeout and messages.captcha_id is not None:
            # 验证码已删除，不说明原因的话成员只会看到空白的私聊
            try:
                await client.send_message(
                    user_id, "您未能完成入群验证，已被移出群组。请重新加入群组后再试。"
                )
            except (errors.RPCError, ConnectionError, ValueError) as e:
                logger.warning("通知用户 {} 验证超时失败: {}", user_id, e)

        try:
            user_service = UserService(app, session)
            (
                cleaned_servers,
                del_success,
                del_detail,
            ) = await cleanup_user_with_server_audit(session, user_id, user_service)
            logger.info("用户 {} 未通过验证，已被移出群组。", user_id)

            cleaned_summary = _format_cleaned_accounts_summary(
                cleaned_servers, del_success, del_detail
            )
            await emit_notification_safely(
                app,
                VerificationRejectAuditPayload(
                    user_id=user_id,
                    user_name=display_name,
                    action="banned" if is_ban else "kicked",
                    reason=reject_reason,
                    cleaned_accounts_summary=cleaned_summary,
                ),
                source_key=f"verify_reject:{user_id}",
                session=session,
            )
        except SQLAlchemyError as e:
            await session.rollback()
            logger.error("移出未验证用户 {} 失败: {}", user_id, e)
        finally:
            await session.close()
    return True

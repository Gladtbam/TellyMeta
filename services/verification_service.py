import asyncio
import contextlib
import hmac
import io
from datetime import datetime, timedelta
from random import Random
from typing import Any, Literal, NamedTuple

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import Button, errors
from telethon.tl.types import InlineButtonTypeWebView, KeyboardInlineButton

from core.app_context import get_current_app
from core.config import get_settings
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from core.telegram_message import TelegramMessage
from core.time_utils import utc_now
from models.orm import PendingVerification
from repositories.config_repo import ConfigRepository
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from repositories.verification_repo import VerificationMessages, VerificationRepository
from services.captcha import draw_captcha, pick_answer
from services.group_members import display_name_or_id
from services.human_check import HumanCheck
from services.join_notice import JoinNotice, get_join_page_url
from services.join_welcome import JoinWelcome, describe_minutes
from services.notification_renderer import (
    VerificationHelpPayload,
    VerificationRejectAuditPayload,
)
from services.notification_service import emit_notification_safely
from services.result import Result
from services.user_service import UserService
from services.verification_audit import get_rejection_digest

settings = get_settings()
KICK_TASK_SEMAPHORE = asyncio.Semaphore(3)  # 限制同时踢人任务的数量
_CAPTCHA_SEMAPHORE = asyncio.Semaphore(5)  # 大量账号同时申请入群时，限制并发发送
_RETRY_SECONDS = 600
# 缺少权限等需要管理员处理的问题，不必频繁重试
_BLOCKED_RETRY_SECONDS = 3600
# 稍后重试可能成功的 Telegram 故障
_TRANSIENT_ERRORS = (
    errors.FloodError,
    errors.ServerError,
    errors.TimedOutError,
    ConnectionError,
)
# 批准后随即到达的入群事件不一定说明是通过申请加入的，须记住以免重复验证
_ADMISSION_MEMORY = timedelta(minutes=5)
_recently_admitted: dict[int, datetime] = {}

# 每道题的选项数；选项太少时，不看图片随便选也有不小的机会通过
_OPTION_COUNT = 9
_BUTTONS_PER_ROW = 3
# 无法完成验证的人请管理员处理后，最多等待多久
_HELP_WAIT = timedelta(hours=24)
# 同时等待处理的人数上限与每人的间隔，避免脚本用求助刷屏管理员的私聊
_MAX_HELP_REQUESTS = 10
_HELP_INTERVAL = timedelta(hours=24)
_helped_at: dict[int, datetime] = {}

_REASON_TIMEOUT = "入群验证超时"
_REASON_WRONG_ANSWER = "入群验证答案错误"


def _remember_admission(user_id: int) -> None:
    """记下刚获批入群的申请者，并清理过期的记录。"""
    oldest = utc_now() - _ADMISSION_MEMORY
    for known_id, admitted_at in list(_recently_admitted.items()):
        if admitted_at < oldest:
            del _recently_admitted[known_id]
    _recently_admitted[user_id] = utc_now()


def _was_just_admitted(user_id: int) -> bool:
    admitted_at = _recently_admitted.get(user_id)
    return admitted_at is not None and utc_now() - admitted_at <= _ADMISSION_MEMORY


def _seeded_random(user_id: int, answer: str, purpose: str) -> Random:
    """返回同一道题每次都相同的随机源。

    每次打开都重新随机的话，取几次选项的交集、或对照几张图片就能得出答案。代码是公开的，
    因此随机种子必须包含只有本程序知道的内容。
    """
    return Random(
        hmac.digest(
            settings.telegram_bot_token.encode(),
            f"{user_id}:{answer}:{purpose}".encode(),
            "sha256",
        )
    )


def _build_options(user_id: int, answer: str) -> list[str]:
    """生成选项，同一道题的选项与顺序固定不变。"""
    rng = _seeded_random(user_id, answer, "options")
    correct = int(answer)
    nearby = [
        number
        for number in range(max(0, correct - 10), correct + 11)
        if number != correct
    ]
    options = [correct, *rng.sample(nearby, _OPTION_COUNT - 1)]
    rng.shuffle(options)
    return [str(option) for option in options]


class Rejection(NamedTuple):
    """未通过验证者的处理结果。"""

    # 未能移出、已安排重试时为 ``False``
    is_removed: bool
    is_banned: bool = False
    # 封禁前还能失败的次数，不限次数时为 ``None``
    attempts_left: int | None = None
    # 需要管理员处理的失败原因
    error: str = ""

    def advice(self, *, is_join_request: bool) -> str:
        """告诉用户接下来可以怎么做。"""
        if self.is_banned:
            return "您多次未通过验证，无法再次加入群组。如有疑问，请联系群组管理员。"
        action = "重新申请加入群组" if is_join_request else "重新加入群组"
        chances = f"，还有 {self.attempts_left} 次机会" if self.attempts_left else ""
        return f"请{action}后再试{chances}。"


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


def _kick_job_id(user_id: int) -> str:
    return f"kick_{user_id}"


def _schedule_kick(
    scheduler: AsyncIOScheduler, user_id: int, delay: timedelta, is_ban: bool = False
) -> None:
    """登记移出任务，取代该成员原有的任务；任务会保存，程序重启后仍会执行。"""
    scheduler.add_job(
        kick_unverified_user,
        "date",
        run_date=utc_now() + delay,
        args=[user_id, is_ban],
        id=_kick_job_id(user_id),
        replace_existing=True,
        misfire_grace_time=None,
    )


def _explain_removal_error(error: Exception) -> str:
    """说明需要管理员处理的原因；暂时性故障不需要处理。"""
    if isinstance(error, _TRANSIENT_ERRORS):
        return ""
    if isinstance(error, errors.ChatAdminRequiredError):
        return "Bot 没有「封禁用户」权限"
    if isinstance(error, errors.UserAdminInvalidError):
        return "对方是群组管理员"
    return str(error)


class VerificationService:
    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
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

        if _was_just_admitted(user_id):
            logger.debug("用户 {} 刚通过入群申请的验证，无需再次验证。", user_id)
            return Result(success=False, message="")
        url = f"https://t.me/{settings.telegram_bot_name.lstrip('@')}"
        try:
            user_name = await self.client.get_user_name(user_id)
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            # 查不到昵称时仍须禁言并验证，否则成员可以直接发言
            logger.warning("查询新成员 {} 的昵称失败: {}", user_id, exc)
            user_name = str(user_id)
        if not user_name:
            logger.info("非法用户名用户 {} 试图加入群组，拒绝验证。", user_id)
            notice_id = await self.client.kick_participant(user_id)
            await self._remove_from_group(join_message_id, notice_id)
            return Result(success=False, message="")
        if await self._is_muted_by_admin(user_id):
            # 通过验证会解除全部限制，已被管理员禁言的成员不能借重新入群恢复发言
            logger.info("用户 {} 已被管理员禁言，重新入群后保持禁言。", user_id)
            return Result(success=False, message="")
        policy_cfg = self.config_repo.get_policy_config()
        timeout_minutes = policy_cfg["verification_timeout_minutes"]
        task = "阅读入群须知、完成人机验证" if JoinNotice.load() else "完成人机验证"
        welcome_message = TelegramMessage.render_markdown(t"""\
            欢迎新成员 [{user_name}](tg://user?id={user_id})！

            请在 **{timeout_minutes} 分钟内私聊我** 点击开始并{task}，否则您将会被移出群组。
        """)
        # buttons = [Button.url("➡️ 前往验证", url)]
        keyboard = [
            [Button.url("➡️ 前往验证", url)],
            [
                Button.inline("✅ 通过", f"join_pass_{user_id}".encode()),
                Button.inline("⛔ 踢出", f"kick_{user_id}".encode()),
                Button.inline("🚫 封禁", f"ban_{user_id}".encode()),
            ],
        ]

        # 未收到离群事件时，重新入群的成员可能还留有上一次的验证
        stale = await self._open_challenge(
            user_id, timeout_minutes, VerificationMessages(join_id=join_message_id)
        )

        try:
            await self.client.ban_user(user_id)  # 先禁言，防止其在验证前发送消息
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            # 仍需发出验证提示，否则成员会在不知情时因超时被移出
            logger.error("禁言待验证用户 {} 失败: {}", user_id, exc)
        if stale is not None:
            await self._remove_prompts(user_id, stale)
        return Result(success=True, message=welcome_message, keyboard=keyboard)

    async def _open_challenge(
        self, user_id: int, timeout_minutes: int, messages: VerificationMessages
    ) -> VerificationMessages | None:
        """登记待验证记录与超时任务，返回被取代的上一次验证。"""
        _schedule_kick(self.scheduler, user_id, timedelta(minutes=timeout_minutes))
        stale = await self.verification_repo.delete(user_id)
        await self.verification_repo.create(user_id, _kick_job_id(user_id), messages)
        return stale

    async def start_join_request(
        self, user_id: int, query_id: int | None = None
    ) -> None:
        """用户申请入群时开始验证，通过后才批准，未通过者不会在群内留下消息。

        Args:
            user_id: 申请者的 Telegram ID。
            query_id: 本 Bot 担任审核 Bot 时收到的查询编号，据此直接弹出验证页面；
                没有编号或无法弹出时，改为私聊发送。
        """
        challenge = await self.verification_repo.get(user_id)
        if challenge is not None and challenge.is_join_request:
            # 撤回后重新申请，或 Telegram 重复推送：沿用已开始的验证，不重新计时
            if query_id is not None:
                await self.verification_repo.set_join_query(user_id, query_id)
                if await self._show_join_page(user_id, query_id):
                    return
            if challenge.captcha_message_id is not None:
                return
        if not await self.client.get_user_name(user_id):
            logger.info("非法用户名用户 {} 申请加入群组，已拒绝。", user_id)
            with contextlib.suppress(errors.RPCError, ConnectionError, ValueError):
                await self.client.answer_join_request(
                    user_id, approved=False, query_id=query_id
                )
            return

        policy_cfg = self.config_repo.get_policy_config()
        stale = await self._open_challenge(
            user_id,
            policy_cfg["verification_timeout_minutes"],
            VerificationMessages(is_join_request=True, join_query_id=query_id),
        )
        if stale is not None:
            await self._remove_prompts(user_id, stale)
        if query_id is not None and await self._show_join_page(user_id, query_id):
            return

        details = await self.create_get_challenge_details(user_id)
        if details is None:
            return
        caption, image_data, keyboard = details
        try:
            async with _CAPTCHA_SEMAPHORE:
                message = await self.client.send_message(
                    user_id, caption, file=image_data, buttons=keyboard
                )
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            # 用户仍可私聊 Bot 点击开始来获取验证码
            logger.warning("向申请入群的用户 {} 发送验证码失败: {}", user_id, exc)
            return
        await self.remember_captcha(user_id, message.id)

    async def _show_join_page(self, user_id: int, query_id: int) -> bool:
        """向申请者弹出验证页面，返回是否成功。"""
        try:
            await self.client.show_join_page(query_id, get_join_page_url())
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            logger.warning("向用户 {} 弹出验证页面失败，改为私聊: {}", user_id, exc)
            return False
        return True

    async def _approve_join_request(self, user_id: int, query_id: int | None) -> bool:
        """批准入群申请；申请已不存在且用户不在群内时返回 ``False``。"""
        # 入群事件可能先于批准的响应到达，因此提前记下
        _remember_admission(user_id)
        is_admitted = False
        try:
            # 申请不存在时，管理员可能已手动批准
            is_admitted = (
                await self.client.answer_join_request(
                    user_id, approved=True, query_id=query_id
                )
                or await self.client.get_participant(user_id) is not None
            )
        finally:
            if not is_admitted:
                _recently_admitted.pop(user_id, None)
        return is_admitted

    async def _allow_speaking(self, user_id: int, mute_minutes: int) -> None:
        """允许新成员发言；设有禁言时长时，由 Telegram 到期后自动解除。"""
        if mute_minutes:
            until = utc_now() + timedelta(minutes=mute_minutes)
            await self.client.ban_user(user_id, until)
        else:
            await self.client.unban_user(user_id)

    async def receive_newcomer(self, user_id: int) -> int:
        """接待不在群内验证的新成员：按设置暂时禁言，并发送欢迎消息。

        管理员施加的禁言保留；上次验证留下的临时禁言会被解除或改为新的时长。

        Returns:
            禁言的分钟数，没有禁言时为 0。
        """
        minutes = JoinWelcome.load().mute_minutes
        try:
            source = await self._get_mute_source(user_id)
            if source == "admin":
                minutes = 0
            elif minutes or source == "bot":
                await self._allow_speaking(user_id, minutes)
        except (errors.RPCError, ConnectionError, TimeoutError, ValueError) as exc:
            # 无法确认现状时不作改动，以免把管理员的禁言改为临时禁言
            logger.warning("设置新成员 {} 的发言权限失败: {}", user_id, exc)
            minutes = 0
        await self._send_welcome(user_id, minutes)
        return minutes

    async def _ban_applicant(self, user_id: int) -> bool:
        """封禁尚未入群的申请者，使其不能再次申请；返回是否成功。"""
        try:
            notice_id = await self.client.kick_and_ban_participant(user_id)
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            logger.warning("封禁多次未通过验证的用户 {} 失败: {}", user_id, exc)
            return False
        await self._remove_from_group(notice_id)
        return True

    async def _attempts_left(self, user_id: int) -> int | None:
        """计入本次失败后，封禁前还能失败的次数；不限次数时返回 ``None``。"""
        policy_cfg = self.config_repo.get_policy_config()
        limit = policy_cfg["verification_max_failures"]
        if limit == 0:
            return None
        failures = await self.verification_repo.count_failures(user_id) + 1
        return max(0, limit - failures)

    async def _expire_captcha(
        self, user_id: int, captcha_id: int | None, text: str
    ) -> None:
        """把申请者未作答的验证码改为说明；申请结束后 Bot 不一定还能向其发送新消息。"""
        if captcha_id is None:
            return
        try:
            await self.client.edit_message(
                user_id, captcha_id, text, clear_buttons=True
            )
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            logger.warning("更新用户 {} 的验证码说明失败: {}", user_id, exc)
            await _remove_messages(self.client, user_id, captcha_id)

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

    async def accept_by_admin(self, user_id: int) -> None:
        """管理员已在 Telegram 中解除成员的临时禁言，不再要求其完成验证。"""
        if not await self.verification_repo.is_unverified_member(user_id):
            return
        messages = await self.verification_repo.delete(user_id)
        with contextlib.suppress(JobLookupError):
            self.scheduler.remove_job(_kick_job_id(user_id))
        if messages is not None:
            logger.info("管理员已解除用户 {} 的禁言，不再要求验证。", user_id)
            await self._remove_prompts(user_id, messages)

    async def close_join_request(self, user_id: int) -> None:
        """申请者未作答就已入群或被封禁时，结束其验证。"""
        challenge = await self.verification_repo.get(user_id)
        if challenge is not None and challenge.is_join_request:
            await self.cancel_verification(user_id)

    @staticmethod
    async def mute_member(
        session: AsyncSession, client: TelethonClientWarper, user_id: int
    ) -> None:
        """由管理员禁言成员，并记录下来以便其重新入群后维持禁言。"""
        await VerificationRepository(session).mark_muted(user_id)
        await client.ban_user(user_id)

    async def _get_mute_source(self, user_id: int) -> Literal["bot", "admin"] | None:
        """成员当前的禁言由谁施加，管理员通过 Bot 禁言的也算作管理员。

        以 Telegram 中的实际状态为准：管理员可能已在 Telegram 中解除禁言，或直接在 Telegram 中禁言。
        """
        is_marked = await self.verification_repo.is_marked_muted(user_id)
        source = await self.client.get_mute_source(user_id)
        if source is None and is_marked:
            await self.verification_repo.clear_muted(user_id)
        return "admin" if source == "bot" and is_marked else source

    async def _is_muted_by_admin(self, user_id: int) -> bool:
        """成员当前是否被管理员禁言；Bot 对新成员施加的临时禁言不算。"""
        try:
            return await self._get_mute_source(user_id) == "admin"
        except (errors.RPCError, ConnectionError, TimeoutError, ValueError) as exc:
            logger.warning("无法读取用户 {} 的禁言状态: {}", user_id, exc)
            return await self.verification_repo.is_marked_muted(user_id)

    async def _turn_into_welcome(
        self, user_id: int, prompt_id: int, mute_minutes: int
    ) -> None:
        """把群内验证提示改为欢迎消息，并按设置安排删除；没有欢迎消息时删除提示。"""
        text = await self._build_welcome(user_id, mute_minutes)
        if not text:
            _schedule_welcome_removal(self.scheduler, prompt_id, timedelta())
            return
        try:
            await self.client.edit_message(
                settings.telegram_chat_id, prompt_id, text, clear_buttons=True
            )
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            # 不能留下仍带有踢出、封禁按钮的验证提示
            logger.warning("更新群组验证欢迎消息失败: {}", exc)
            _schedule_welcome_removal(self.scheduler, prompt_id, timedelta())
        else:
            await self._keep_welcome(prompt_id)

    async def _send_welcome(self, user_id: int, mute_minutes: int) -> None:
        """在群内发送欢迎消息，并按设置安排删除。"""
        text = await self._build_welcome(user_id, mute_minutes)
        if not text:
            return
        try:
            message = await self.client.send_message(settings.telegram_chat_id, text)
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            logger.warning("发送群组欢迎消息失败: {}", exc)
        else:
            await self._keep_welcome(message.id)

    async def _keep_welcome(self, message_id: int) -> None:
        """按设置的时长保留欢迎消息。"""
        if keep_minutes := JoinWelcome.load().keep_minutes:
            _schedule_welcome_removal(
                self.scheduler, message_id, timedelta(minutes=keep_minutes)
            )

    async def _build_welcome(self, user_id: int, mute_minutes: int) -> str:
        """按管理员填写的内容生成欢迎消息；不需要发送时返回空字符串。"""
        welcome = JoinWelcome.load()
        if not welcome.text:
            return ""
        return welcome.render(
            user_id,
            await display_name_or_id(self.client, user_id),
            await self.get_chat_title() if welcome.needs_chat_title else "",
            mute_minutes,
        )

    async def issue_captcha(
        self, challenge: PendingVerification
    ) -> tuple[list[str], io.BytesIO]:
        """生成验证码，返回打乱顺序的选项与图片。"""
        user_id = challenge.id
        # 重复点击开始时题目不变，否则点选上一张图片的正确答案会被移出群组
        answer = challenge.captcha_answer or await self.verification_repo.set_answer(
            user_id, str(pick_answer())
        )
        image = await asyncio.to_thread(
            draw_captcha, int(answer), _seeded_random(user_id, answer, "image")
        )
        return _build_options(user_id, answer), image

    async def get_chat_title(self) -> str:
        """返回主群名称，暂时读取不到时返回“群组”。"""
        title = ""
        with contextlib.suppress(errors.RPCError, ConnectionError, ValueError):
            title = await self.client.get_chat_title()
        return title or "群组"

    async def create_get_challenge_details(self, user_id: int):
        """返回私聊中的说明文字、验证码图片与按钮；需要阅读须知时改为打开小程序的按钮。"""
        challenge = await self.verification_repo.get(user_id)
        if not challenge:
            return None

        policy_cfg = self.config_repo.get_policy_config()
        timeout_minutes = policy_cfg["verification_timeout_minutes"]
        image_data: io.BytesIO | None = None
        keyboard: list[list[Any]]
        has_notice = JoinNotice.load() is not None
        if not has_notice and HumanCheck.load() is None:
            options, image_data = await self.issue_captcha(challenge)
            buttons = [
                Button.inline(option, f"verify_{option}".encode()) for option in options
            ]
            keyboard = [
                buttons[start : start + _BUTTONS_PER_ROW]
                for start in range(0, len(buttons), _BUTTONS_PER_ROW)
            ]
            action = "算出图中算式的结果，选择正确答案"
        else:
            page = InlineButtonTypeWebView(url=get_join_page_url())
            label = "📖 阅读入群须知" if has_notice else "✅ 开始验证"
            keyboard = [[KeyboardInlineButton(text=label, type=page)]]
            action = "点击下方按钮，" + (
                "阅读入群须知并完成验证" if has_notice else "完成真人验证"
            )
        if not challenge.is_join_request:
            caption = f"欢迎！请在入群后 **{timeout_minutes} 分钟内**{action}："
            return caption, image_data, keyboard

        chat_title = await self.get_chat_title()
        caption = TelegramMessage.render_markdown(t"""\
            您正在申请加入 **{chat_title}**。

            请在 **{timeout_minutes} 分钟内**{action}，通过后会自动批准。
        """)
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

        if refusal := await self._find_blocker(challenge):
            return Result(success=False, message=refusal)
        if challenge.captcha_answer is None:
            # 启用真人验证后不再出题，只能在小程序中完成
            return Result(
                success=False, message="请在小程序中完成验证。发送 /start 获取入口。"
            )
        if challenge.captcha_answer != answer:
            is_join_request = challenge.is_join_request
            with contextlib.suppress(JobLookupError):
                self.scheduler.remove_job(challenge.scheduler_job_id)
            rejection = await reject_unverified_user(user_id, _REASON_WRONG_ANSWER)
            advice = rejection.advice(is_join_request=is_join_request)
            return Result(success=False, message=f"答案错误。{advice}")
        return await self._admit(challenge)

    async def confirm_human(self, user_id: int, token: str) -> Result:
        """核验小程序中取得的真人验证令牌，通过后批准入群或解除禁言。

        没有通过不算答错：令牌可能只是过期了，重新验证即可。
        """
        challenge = await self.verification_repo.get(user_id)
        if challenge is None:
            return Result(
                success=False, message="验证已结束或已超时，请重新申请加入群组。"
            )
        if refusal := await self._find_blocker(challenge):
            return Result(success=False, message=refusal)
        check = HumanCheck.load()
        if check is None:
            return Result(success=False, message="验证方式已更换，请重新验证。")
        # 等待 Cloudflare 期间不占用数据库连接
        await self.verification_repo.session.commit()
        if refusal := await check.find_refusal(token):
            return Result(success=False, message=refusal)
        return await self._admit(challenge)

    async def approve_by_admin(
        self, user_id: int, prompt_id: int | None = None
    ) -> Result:
        """由管理员代替验证，直接批准入群或解除禁言。

        Args:
            user_id: 待验证者的 Telegram ID。
            prompt_id: 管理员点击的群内验证提示，验证记录已不存在时删除它。

        Returns:
            给管理员看的操作结果。
        """
        name = await display_name_or_id(self.client, user_id)
        challenge = await self.verification_repo.get(user_id)
        if challenge is None:
            await self._remove_from_group(prompt_id)
            return Result(success=False, message=f"{name} 的验证已结束，无法再操作。")
        is_join_request = challenge.is_join_request
        if await self._end_if_muted(challenge):
            return Result(
                success=False,
                message=f"{name} 已被其他管理员禁言，验证已结束，没有解除禁言。",
            )
        result = await self._admit(challenge)
        if not result.success:
            return Result(
                success=False,
                message=f"没能让 {name} 通过，对方的申请可能已失效，也可能是 Telegram 暂时故障。",
            )
        with contextlib.suppress(errors.RPCError, ConnectionError, ValueError):
            await self.client.send_message(
                user_id, f"管理员已让您通过验证。{result.extra_data}"
            )
        action = "批准入群" if is_join_request else "通过验证"
        return Result(success=True, message=f"已让 {name} {action}。")

    async def is_pending(self, user_id: int) -> bool:
        """验证是否仍未结束。"""
        return await self.verification_repo.get(user_id) is not None

    async def request_help(self, user_id: int) -> Result:
        """无法完成验证时请管理员处理，等待期间不按原来的时限移出。"""
        challenge = await self.verification_repo.get(user_id)
        if challenge is None:
            return Result(
                success=False, message="验证已结束或已超时，请重新申请加入群组。"
            )
        if refusal := await self._find_blocker(challenge):
            return Result(success=False, message=refusal)
        if challenge.is_help_requested:
            return Result(success=True, message="已经通知过管理员，请耐心等待。")
        now = utc_now()
        for other_id, helped_at in list(_helped_at.items()):
            if now - helped_at >= _HELP_INTERVAL:
                del _helped_at[other_id]
        if user_id in _helped_at:
            return Result(
                success=False, message="您刚刚请求过一次，请直接联系群组管理员。"
            )
        if await self.verification_repo.count_help_requests() >= _MAX_HELP_REQUESTS:
            return Result(success=False, message="现在等待处理的人太多，请稍后再试。")
        if not await self.verification_repo.set_help_requested(user_id, True):
            return Result(success=True, message="已经通知过管理员，请耐心等待。")
        name = await display_name_or_id(self.client, user_id)
        is_sent = await emit_notification_safely(
            self.app,
            VerificationHelpPayload(
                user_id=user_id,
                user_name=name,
                is_join_request=challenge.is_join_request,
                wait_hours=int(_HELP_WAIT.total_seconds() // 3600),
                buttons=[
                    [
                        Button.inline("✅ 通过", f"join_pass_{user_id}".encode()),
                        Button.inline("⛔ 拒绝", f"join_deny_{user_id}".encode()),
                        Button.inline("🚫 封禁", f"join_ban_{user_id}".encode()),
                    ]
                ],
            ),
            source_key=f"verify_help:{user_id}",
        )
        if not is_sent:
            await self.verification_repo.set_help_requested(user_id, False)
            return Result(
                success=False, message="暂时无法通知管理员，请直接联系群组管理员。"
            )
        _helped_at[user_id] = now
        _schedule_kick(self.scheduler, user_id, _HELP_WAIT)
        return Result(
            success=True,
            message="已通知管理员。等待期间不会超时，您也可以继续尝试验证。",
        )

    async def _find_blocker(self, challenge: PendingVerification) -> str | None:
        """返回现在不能完成验证的原因。"""
        if JoinNotice.load() is not None and not challenge.is_notice_read:
            # 须知在发出验证码之后才启用，或有人绕过页面直接作答
            return "请先阅读入群须知。发送 /start 获取入口。"
        # 先于答案检查：移出群组会解除全部限制，故意答错后重新入群就能绕过禁言
        if await self._end_if_muted(challenge):
            return "您已被管理员禁言，如有疑问请联系管理员。"
        return None

    async def _end_if_muted(self, challenge: PendingVerification) -> bool:
        """等待验证期间被管理员禁言的，结束验证并保留禁言。"""
        user_id = challenge.id
        # 申请者尚未入群，Telegram 会在其入群后维持原有禁言
        if challenge.is_join_request or not await self._is_muted_by_admin(user_id):
            return False
        job_id = challenge.scheduler_job_id
        messages = await self.verification_repo.delete(user_id)
        with contextlib.suppress(JobLookupError):
            self.scheduler.remove_job(job_id)
        if messages is not None:
            await self._remove_prompts(user_id, messages)
        return True

    async def _admit(self, challenge: PendingVerification) -> Result:
        """让待验证者通过：批准入群申请或解除禁言，并清理本次验证的消息。

        通过时 ``extra_data`` 为接下来能否发言的说明。
        """
        user_id = challenge.id
        job_id = challenge.scheduler_job_id
        answer = challenge.captcha_answer
        is_join_request = challenge.is_join_request
        # 以删除记录抢占处理权，与超时移出任务互斥
        messages = await self.verification_repo.delete(user_id)
        if messages is None:
            advice = Rejection(True).advice(is_join_request=is_join_request)
            return Result(success=False, message=f"验证已超时，{advice}")
        mute_minutes = JoinWelcome.load().mute_minutes
        action = "批准入群" if is_join_request else "更新发言权限"
        is_admitted = True
        try:
            if is_join_request:
                is_admitted = await self._approve_join_request(
                    user_id, messages.join_query_id
                )
            else:
                await self._allow_speaking(user_id, mute_minutes)
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            # 恢复记录并保留超时任务，用户可再次作答重试
            logger.error("用户 {} 验证通过但{}失败: {}", user_id, action, exc)
            await self.verification_repo.create(user_id, job_id, messages, answer)
            return Result(
                success=False,
                message=f"验证通过，但{action}失败，请稍后重试。",
            )
        with contextlib.suppress(JobLookupError):
            self.scheduler.remove_job(job_id)

        await _remove_messages(self.client, user_id, messages.captcha_id)
        if not is_admitted:
            return Result(
                success=False, message="您的入群申请已失效，请重新申请加入群组。"
            )
        await self.verification_repo.clear_failures(user_id)
        if is_join_request:
            mute_minutes = await self.receive_newcomer(user_id)
        elif messages.prompt_id is not None:
            await self._turn_into_welcome(user_id, messages.prompt_id, mute_minutes)
        outcome = "已批准您加入群组。" if is_join_request else ""
        if mute_minutes:
            length = describe_minutes(mute_minutes)
            outcome += f"入群后 {length}内不能发言，到时会自动恢复。"
        outcome = outcome or "您现在可以在群组中发言了。"
        return Result(success=True, message=f"验证成功！{outcome}", extra_data=outcome)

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
        user_name = await display_name_or_id(self.client, user_id)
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
        rejection = await reject_unverified_user(user_id, reject_reason, is_ban=is_ban)
        if not rejection.is_removed:
            cause = f"：{rejection.error}。" if rejection.error else "，"
            return Result(
                success=False,
                message=f"无法移出 {user_name}{cause}稍后会自动重试。",
            )

        action = "移出群组并封禁" if is_ban else "移出群组"
        return Result(success=True, message=f"已将 {user_name} {action}。")


async def recover_verifications(app: FastAPI) -> None:
    """为没有超时任务的待验证记录重新计时。

    停机瞬间登记的任务，以及从备份恢复后的数据库，都可能只有记录而没有任务；不补上的话，
    成员会一直处于禁言状态。
    """
    async with async_session() as session:
        service = VerificationService(app, session)
        timeout = service.config_repo.get_policy_config()[
            "verification_timeout_minutes"
        ]
        for challenge in await service.verification_repo.list_all():
            if app.state.scheduler.get_job(challenge.scheduler_job_id) is None:
                logger.warning("用户 {} 的验证没有超时任务，已重新计时。", challenge.id)
                _schedule_kick(
                    app.state.scheduler,
                    challenge.id,
                    _HELP_WAIT
                    if challenge.is_help_requested
                    else timedelta(minutes=timeout),
                )


async def kick_unverified_user(user_id: int, is_ban: bool = False) -> bool:
    """验证超时任务，见 ``reject_unverified_user``；返回是否已处理完毕、无需重试。"""
    rejection = await reject_unverified_user(user_id, _REASON_TIMEOUT, is_ban=is_ban)
    return rejection.is_removed


async def reject_unverified_user(
    user_id: int, reason: str, *, is_ban: bool = False
) -> Rejection:
    """拒绝入群申请，或将已入群的成员移出并清理关联账号，然后通知管理员。

    Args:
        user_id: 未通过验证者的 Telegram ID。
        reason: 写入管理员通知的原因；超时与答错会计入失败次数，达到上限时自动封禁。
        is_ban: 是否由管理员要求封禁。
    """
    app = get_current_app()

    client: TelethonClientWarper = app.state.telethon_client
    display_name = await display_name_or_id(client, user_id)

    async with KICK_TASK_SEMAPHORE, async_session() as session:
        service = VerificationService(app, session)
        # 以删除待验证记录作为执行凭据：等待期间用户可能已通过验证，此时不得再移出或删号
        messages = await service.verification_repo.delete(user_id)
        if messages is None:
            logger.debug("用户 {} 已无待验证记录，跳过移出。", user_id)
            return Rejection(True)
        is_join_request = messages.is_join_request
        is_timeout = reason == _REASON_TIMEOUT and not is_ban
        if (
            is_timeout
            and not is_join_request
            and await service._is_muted_by_admin(user_id)
        ):
            # 移出群组会解除管理员的禁言；保持禁言即可，不必移出
            logger.info("用户 {} 已被管理员禁言，验证超时后不移出。", user_id)
            await service._remove_prompts(user_id, messages)
            return Rejection(True)

        # 验证码未能送达、页面也没有打开的申请者没有机会作答，不计为失败；
        # 已请管理员处理却没有等到的人也一样
        is_failure = (
            is_timeout
            and not messages.is_help_requested
            and (not is_join_request or messages.is_delivered)
        ) or reason == _REASON_WRONG_ANSWER
        attempts_left = await service._attempts_left(user_id) if is_failure else None
        is_banned = is_ban or attempts_left == 0
        notice_id: int | None = None
        try:
            if is_join_request:
                if not await client.answer_join_request(
                    user_id, approved=False, query_id=messages.join_query_id
                ):
                    logger.info("用户 {} 的入群申请已撤回或已被处理。", user_id)
                    await service._remove_prompts(user_id, messages)
                    return Rejection(True)
                is_banned = is_banned and await service._ban_applicant(user_id)
            elif is_banned:
                notice_id = await client.kick_and_ban_participant(user_id)
            else:
                notice_id = await client.kick_participant(user_id)
        except errors.UserNotParticipantError:
            logger.debug("用户 {} 已不在群内。", user_id)
        except (errors.RPCError, ConnectionError, ValueError) as e:
            is_transient = isinstance(e, _TRANSIENT_ERRORS)
            if is_join_request and not is_transient:
                # 申请仍留给管理员审批，用户可以重新申请
                logger.warning("拒绝用户 {} 的入群申请失败: {}", user_id, e)
                is_failure, is_banned, attempts_left = False, is_ban, None
            else:
                # 成员仍在群内：保留验证记录并重试，不能清理账号或谎报已移出
                delay = _RETRY_SECONDS if is_transient else _BLOCKED_RETRY_SECONDS
                delay = max(delay, getattr(e, "seconds", 0))
                logger.error("移出用户 {} 失败，{} 秒后重试: {}", user_id, delay, e)
                _schedule_kick(
                    app.state.scheduler, user_id, timedelta(seconds=delay), is_ban
                )
                await service.verification_repo.create(
                    user_id, _kick_job_id(user_id), messages
                )
                return Rejection(False, error=_explain_removal_error(e))

        if is_banned:
            # 管理员日后解封时重新计数
            await service.verification_repo.clear_failures(user_id)
        elif is_failure:
            await service.verification_repo.record_failure(user_id)
        rejection = Rejection(True, is_banned, attempts_left)
        advice = rejection.advice(is_join_request=is_join_request)
        cause = (
            "管理员没有及时处理"
            if messages.is_help_requested
            else "您未在时限内完成验证"
        )

        if is_join_request:
            if is_timeout:
                await service._expire_captcha(
                    user_id,
                    messages.captcha_id,
                    f"{cause}，入群申请已失效。{advice}",
                )
            else:
                await service._remove_prompts(user_id, messages)
        else:
            await service.remove_traces(user_id, messages, notice_id)
            if is_timeout and messages.captcha_id is not None:
                # 验证码已删除，不说明原因的话成员只会看到空白的私聊
                try:
                    await client.send_message(
                        user_id, f"{cause}，已被移出群组。{advice}"
                    )
                except (errors.RPCError, ConnectionError, ValueError) as e:
                    logger.warning("通知用户 {} 验证超时失败: {}", user_id, e)

        try:
            cleaned_summary = ""
            if not is_join_request:
                (
                    cleaned_servers,
                    del_success,
                    del_detail,
                ) = await cleanup_user_with_server_audit(
                    session, user_id, UserService(app, session)
                )
                cleaned_summary = _format_cleaned_accounts_summary(
                    cleaned_servers, del_success, del_detail
                )
            logger.info("用户 {} 未通过验证，已被移出群组或拒绝申请。", user_id)
            if is_banned and not is_ban:
                reason = f"{reason}，连续失败达到上限"
            await get_rejection_digest(app).add(
                VerificationRejectAuditPayload(
                    user_id=user_id,
                    user_name=display_name,
                    action="banned"
                    if is_banned
                    else "declined"
                    if is_join_request
                    else "kicked",
                    reason=reason,
                    cleaned_accounts_summary=cleaned_summary,
                ),
                session,
            )
        except SQLAlchemyError as e:
            await session.rollback()
            logger.error("移出未验证用户 {} 失败: {}", user_id, e)
        finally:
            await session.close()
    return rejection

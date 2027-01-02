"""媒体账号注册。"""

import asyncio
from typing import Literal

from httpx2 import (
    ConnectError,
    ConnectTimeout,
    HTTPError,
    HTTPStatusError,
    TimeoutException,
)
from loguru import logger

from clients.media_service import MediaService
from core.media_utils import get_account_lock, get_media_name_lock
from core.telegram_message import TelegramMessage
from core.time_utils import format_local, utc_now
from models.orm import RegistrationMode, ScoreReason, ServerInstance
from models.user_policy import (
    build_default_user_policy_patch,
    merge_user_policy,
    parse_server_default_user_policy,
)
from repositories.config_repo import ConfigRepository
from services.accounts.external_verification import ExternalVerification
from services.accounts.login_info import render_login_info
from services.accounts.media_name import (
    MEDIA_NAME_REQUIRED,
    is_same_media_name,
    normalize_media_name,
)
from services.accounts.permissions import AccountPermissions
from services.human_check import HumanCheck
from services.job_schedule import schedule_account_lifecycle_jobs
from services.notification_renderer import (
    EffectiveEconomyContext,
    SelfActionReceiptPayload,
)
from services.registration_announcement_service import (
    CloseReason,
    parse_registration_deadline,
    sync_registration_announcement,
)
from services.result import Result

# 创建账号超时后媒体服务器可能仍在处理，间隔多久再查一次、最多查几次
_CREATED_LOOKUP_INTERVAL_SECONDS = 5.0
_CREATED_LOOKUP_ATTEMPTS = 3


class AccountRegistration(ExternalVerification, AccountPermissions):
    """注册账号，失败时退还积分、名额与验证码。"""

    async def register(
        self,
        user_id: int,
        media_name: str,
        server_id: int,
        skip_checks: bool = False,
        *,
        emit_receipt: bool = True,
        verification_input: str = "",
        human_check_token: str = "",
    ) -> Result:
        """在指定服务器上注册新媒体账号，按服务器注册模式扣费或落库并调度生命周期任务。

        Args:
            user_id (int): 用户的 Telegram ID。
            media_name (str): 用户为新账号填写的登录用户名。
            server_id (int): 目标媒体服务器 ID。
            skip_checks (bool): 是否跳过注册模式及余额前置校验（激活码注册时为 ``True``）。
            emit_receipt (bool): 是否通过统一通知管线发射脱敏自助注册回执（同步敏感弹窗通道调用时可置 ``False``）。
            verification_input (str): 外部验证模式下用户填写的验证码或链接。
            human_check_token (str): 开放注册时，在小程序中完成真人验证取得的令牌。

        Returns:
            注册结果 ``Result``（成功时包含外部账号初始密码提示）；没有填写用户名时
            ``extra_data`` 为 ``MEDIA_NAME_REQUIRED``。
        """
        # 同一成员可能同时点击注册与兑换注册码，两次创建会互相把对方的账号当成残留清理
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            server = await self.server_repo.get_by_id(server_id)
            if not server or not server.is_enabled:
                return Result(False, "该服务器不存在或已停用。")

            if await self.media_repo.get_by_id(user_id, server_id):
                return Result(
                    False,
                    TelegramMessage.render_markdown(
                        t"您已经在 **{server.name}** 注册过了，无需重复注册。"
                    ),
                )

            media_service: MediaService | None = self.media_clients.get(server_id)
            if not media_service:
                return Result(False, "服务器连接实例未找到，请联系管理员。")

            if not media_name.strip():
                return Result(False, "请填写用户名。", extra_data=MEDIA_NAME_REQUIRED)
            try:
                name = normalize_media_name(media_name)
            except ValueError as exc:
                return Result(False, str(exc))

            async with get_media_name_lock(server_id, name):
                return await self._register(
                    user_id,
                    name,
                    server,
                    media_service,
                    skip_checks,
                    emit_receipt=emit_receipt,
                    verification_input=verification_input,
                    human_check_token=human_check_token,
                )

    async def _register(
        self,
        user_id: int,
        media_name: str,
        server: ServerInstance,
        media_service: MediaService,
        skip_checks: bool,
        *,
        emit_receipt: bool,
        verification_input: str,
        human_check_token: str,
    ) -> Result:
        server_id = server.id
        mode = server.registration_mode
        if not skip_checks and mode == RegistrationMode.CLOSE:
            return Result(False, "该服务器当前未开放注册。")
        # 先确认用户名可用，再扣除积分、名额或占用验证码
        if refusal := await self._find_name_refusal(user_id, media_service, media_name):
            return Result(False, refusal)
        # 令牌只能使用一次，因此放在其他不会改变状态的检查之后
        check = None if skip_checks else HumanCheck.for_signup(mode)
        if check and (refusal := await check.find_refusal(human_check_token)):
            return Result(False, refusal)
        server_name = server.name
        reserved_score = 0
        reserved_count = False
        reserved_verification: str | None = None

        if skip_checks or mode == RegistrationMode.OPEN:
            pass
        elif mode == RegistrationMode.COUNT:
            slot = await self.server_repo.take_registration_slot(server_id, user_id)
            if slot == "used":
                return Result(False, "本次开放注册，您已经用过一个名额。")
            if slot == "full":
                await self._close_registration(server_id, "count_exhausted")
                return Result(False, "该服务器注册名额已满。")
            reserved_count = True
        elif mode == RegistrationMode.TIME:
            deadline = parse_registration_deadline(server.registration_time_limit)
            if deadline is None or deadline <= utc_now():
                await self._close_registration(server_id, "time_expired")
                return Result(False, "该服务器开放注册时间已截止。")
        elif mode == RegistrationMode.DEFAULT:
            allowed, reason = self.config_repo.check_points_feature(
                ConfigRepository.KEY_ENABLE_POINTS_REGISTER
            )
            if not allowed:
                return Result(
                    False,
                    f"{reason} 当前仅支持通过激活码注册该服务器。",
                )
            register_score = max(
                0, int(await self.telegram_repo.get_renew_score(scope="register"))
            )
            if not await self.telegram_repo.deduct_score_if_sufficient(
                user_id,
                register_score,
                reason=ScoreReason.REGISTER,
                detail=server_name,
            ):
                return Result(
                    False, f"您的积分不足，注册该服务器需要 **{register_score}** 积分。"
                )
            reserved_score = register_score
        elif mode == RegistrationMode.EXTERNAL:
            verified = await self._verify_external_user(server, verification_input)
            if not verified.success:
                return verified
            reserved_verification = str(verified.extra_data)
            if not await self.server_repo.claim_verification(
                server_id, reserved_verification, user_id
            ):
                return Result(False, "该验证码已被使用，无法再次注册。")
        else:
            return Result(False, "该服务器当前未开放注册。")

        created_media_id: str | None = None
        try:
            media_user_dto, pw = await media_service.create(media_name)
            if not media_user_dto or not media_user_dto.Id or pw is None:
                await self._rollback_registration_cost(
                    user_id,
                    server_id,
                    server_name,
                    reserved_score,
                    reserved_count,
                    reserved_verification,
                )
                return Result(False, "注册失败，无法创建账户，请联系管理员。")

            # Jellyfin UserDto.Id 为 UUID 对象，落库与路径拼接前统一归一化为字符串
            media_user_id: str = str(media_user_dto.Id)
            created_media_id = media_user_id

            # 先应用默认 UserPolicy 模板及初始权限/NSFW策略，若失败则尚未写入本地记录，可直接清理外部账户
            policy_spec = parse_server_default_user_policy(server.default_user_policy)
            policy_patch = build_default_user_policy_patch(
                policy_spec, server.server_type
            )
            # 以新账号的现有策略为基底：Jellyfin 要求提交认证器等必填字段，不能只发送改动项
            base_policy = getattr(media_user_dto, "Policy", None)
            if base_policy is None:
                fetched_info, _ = await self._fetch_external_user(
                    media_service, media_user_id
                )
                base_policy = fetched_info.Policy if fetched_info else None
            await self._apply_nsfw_policy(
                media_service,
                media_user_id,
                server,
                enable_nsfw=bool(server.nsfw_enabled),
                current_policy=merge_user_policy(base_policy, policy_patch),
            )

            reg_now = self._now()
            media_user = await self.media_repo.create(
                user_id=user_id,
                server_id=server_id,
                media_id=media_user_id,
                media_name=media_name,
                expiry_months=self._get_server_expiry_months(server),
                now=reg_now,
            )
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.error("{}: {} 注册失败: {}", media_name, user_id, e)
            await self.media_repo.session.rollback()

            cleanup_ok = True
            if created_media_id is None:
                try:
                    created_media_id = await self._find_unconfirmed_account(
                        media_service, server_id, media_name, e
                    )
                except (HTTPError, ValueError) as lookup_err:
                    cleanup_ok = False
                    logger.critical(
                        "无法确认外部账户是否已创建，请管理员核对: server_id={}, username={}, err={}",
                        server_id,
                        media_name,
                        lookup_err,
                    )
            if created_media_id is not None:
                cleanup_ok = await self._cleanup_orphan_media_user(
                    media_service, server_id, user_id, media_name, created_media_id
                )

            await self._rollback_registration_cost(
                user_id,
                server_id,
                server_name,
                reserved_score,
                reserved_count,
                reserved_verification,
            )

            if not cleanup_ok:
                return Result(
                    False,
                    "注册失败，本地记录保存或初始化异常且外部账户清理未完成，请联系管理员核对处理。",
                )
            return Result(False, "注册失败，请联系管理员")

        # 本地记录已落库，注册就此生效；以下均为附加动作，不得再触发上面的清理与退款
        schedule_account_lifecycle_jobs(
            self._get_scheduler(),
            media_user,
            now=reg_now,
        )

        if reserved_count:
            await self._refresh_count_registration(server_id)

        if emit_receipt:
            await self._emit_notification(
                SelfActionReceiptPayload(
                    action_type="register",
                    server_name=server.name,
                    media_name=media_name,
                    expires_at=media_user.expires_at,
                    cost_score=reserved_score,
                    economy=EffectiveEconomyContext.from_cache(server),
                ),
                user_id=user_id,
                server_id=server_id,
                source_key=f"self_register:{user_id}:{server_id}",
            )

        return Result(
            True,
            TelegramMessage.render_markdown(t"""\
            🎉 **注册成功！**

            {render_login_info(server, media_name, pw):raw}

            有效期至: {format_local(media_user.expires_at, "%Y-%m-%d")}
            请尽快登录并修改密码，祝您观影愉快！
        """),
        )

    async def _find_name_refusal(
        self, user_id: int, media_service: MediaService, media_name: str
    ) -> str | None:
        """返回不能使用该用户名注册的原因。"""
        if reason := self._find_blocked_reason(user_id, media_name):
            return reason
        try:
            is_taken = await self._find_media_id(media_service, media_name) is not None
        except HTTPError, ValueError:
            return "暂时无法连接媒体服务器，请稍后重试。"
        return f"用户名 {media_name} 已被使用，请换一个。" if is_taken else None

    async def _close_registration(
        self, server_id: int, reason: Literal["count_exhausted", "time_expired"]
    ) -> None:
        """将名额用尽或已到期的服务器切回默认注册模式，并关闭其置顶公告。"""
        await self.server_repo.update(
            server_id, registration_mode=RegistrationMode.DEFAULT
        )
        await self._safe_sync_registration_announcement(server_id, close_reason=reason)

    async def _refresh_count_registration(self, server_id: int) -> None:
        """名额模式注册成功后刷新公告剩余名额；名额归零时关闭开放注册。"""
        server = await self.server_repo.get_by_id(server_id, fresh=True)
        if server is None or server.registration_mode != RegistrationMode.COUNT:
            return
        if int(server.registration_count_limit or 0) <= 0:
            await self._close_registration(server_id, "count_exhausted")
        else:
            await self._safe_sync_registration_announcement(server_id)

    async def _safe_sync_registration_announcement(
        self,
        server_id: int,
        *,
        close_reason: CloseReason = "manual",
    ) -> None:
        """非致命同步服务器开放注册主群置顶公告状态，避免 Telegram 异常影响注册主流程。"""
        try:
            await sync_registration_announcement(
                self.app,
                self.server_repo.session,
                server_id,
                close_reason=close_reason,
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                "同步服务器 {} 开放注册置顶公告状态失败（不影响注册结果）: {}",
                server_id,
                exc,
            )

    async def _rollback_registration_cost(
        self,
        user_id: int,
        server_id: int,
        server_name: str,
        reserved_score: int,
        reserved_count: bool,
        reserved_verification: str | None,
    ) -> None:
        """全额恢复注册失败时本次占用的积分、名额或外部验证。

        Args:
            user_id (int): 用户的 Telegram ID
            server_id (int): 服务器 ID
            server_name (str): 服务器名称，记入积分明细
            reserved_score (int): 本次扣减的积分数
            reserved_count (bool): 本次是否扣减了名额
            reserved_verification (str | None): 本次占用的外部验证指纹
        """
        if reserved_score > 0:
            await self.telegram_repo.update_score(
                user_id,
                reserved_score,
                reason=ScoreReason.REGISTER,
                detail=server_name,
            )
        if reserved_count:
            await self.server_repo.return_registration_slot(server_id, user_id)
        if reserved_verification is not None:
            await self.server_repo.release_verification(
                server_id, reserved_verification
            )

    @staticmethod
    async def _find_media_id(media_service: MediaService, username: str) -> str | None:
        """按用户名查找外部账号。"""
        for user in await media_service.list_users():
            if is_same_media_name(user.Name, username):
                return str(user.Id)
        return None

    async def _find_unconfirmed_account(
        self,
        media_service: MediaService,
        server_id: int,
        username: str,
        error: Exception,
    ) -> str | None:
        """创建请求没有得到确认时，查找媒体服务器实际上是否已建好账号。

        创建前已确认该用户名未被占用，因此查到的账号就是本次创建的；唯一的例外是其他用户的
        改名请求延迟生效，这类账号在本地已有记录。

        Args:
            media_service: 目标媒体服务器客户端。
            server_id: 目标媒体服务器 ID。
            username: 本次注册使用的用户名。
            error: 创建过程抛出的异常。
        """
        if isinstance(error, (ConnectError, ConnectTimeout)):
            return None  # 请求未送达
        if (
            isinstance(error, HTTPStatusError)
            and error.response.is_client_error
            and error.request.url.path.endswith("/Users/New")
        ):
            return None  # 服务器拒绝创建；同名账号是其他人在此期间创建的
        attempts = (
            _CREATED_LOOKUP_ATTEMPTS if isinstance(error, TimeoutException) else 1
        )
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(_CREATED_LOOKUP_INTERVAL_SECONDS)
            if media_id := await self._find_media_id(media_service, username):
                owner = await self.media_repo.find_user_id(server_id, media_id)
                return media_id if owner is None else None
        return None

    async def _cleanup_orphan_media_user(
        self,
        media_service: MediaService,
        server_id: int,
        user_id: int,
        username: str,
        media_id: str,
    ) -> bool:
        """清理或协调外部建号成功但本地保存/初始化失败遗留的外部账户。

        若外部删除成功或返回 404（已不存在），返回 True；
        若外部删除失败，尝试禁用该账户并记录核对日志后返回 False。
        """
        try:
            await media_service.delete_user(media_id)
            logger.info(
                "注册失败已清理外部媒体账户: server_id={}, user_id={}, media_id={}",
                server_id,
                user_id,
                media_id,
            )
            return True
        except HTTPStatusError as e:
            if e.response.status_code == 404:
                logger.info(
                    "注册失败清理时外部账户已不存在(404): server_id={}, user_id={}, media_id={}",
                    server_id,
                    user_id,
                    media_id,
                )
                return True
            logger.error(
                "清理外部孤儿账户失败: server_id={}, user_id={}, username={}, media_id={}, status={}",
                server_id,
                user_id,
                username,
                media_id,
                e.response.status_code,
            )
        except (HTTPError, ValueError) as e:
            logger.error(
                "清理外部孤儿账户失败: server_id={}, user_id={}, username={}, media_id={}, err={}",
                server_id,
                user_id,
                username,
                media_id,
                e,
            )

        # 外部删除失败时，先禁用该账户，避免留下可正常使用的未纳管账户
        try:
            await media_service.ban_or_unban(media_id, is_ban=True)
            logger.warning(
                "外部孤儿账户删除失败，已先行禁用等待核对: server_id={}, user_id={}, media_id={}",
                server_id,
                user_id,
                media_id,
            )
        except (HTTPError, ValueError) as ban_err:
            logger.critical(
                "外部孤儿账户删除与禁用均失败，请管理员立即核对: server_id={}, user_id={}, username={}, media_id={}, err={}",
                server_id,
                user_id,
                username,
                media_id,
                ban_err,
            )
        return False

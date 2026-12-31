"""媒体账号业务服务。"""

from httpx2 import HTTPError
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError

from clients.media_service import MediaService
from core.media_utils import get_account_lock
from core.telegram_message import TelegramMessage
from core.time_utils import format_local
from models.orm import MEDIA_SERVER_LABELS, MediaUser, ScoreReason
from models.protocols import User
from repositories.config_repo import ConfigRepository
from services.accounts.lifecycle import AccountLifecycle
from services.accounts.login_info import render_login_info
from services.accounts.login_lock import forget_login_locked
from services.accounts.media_name import MEDIA_NAME_REQUIRED, AccountRename
from services.accounts.registration import AccountRegistration
from services.external_accounts import (
    delete_external_account,
    sync_external_disabled_state,
)
from services.job_schedule import remove_account_lifecycle_jobs
from services.notification_renderer import (
    EffectiveEconomyContext,
    SelfActionReceiptPayload,
)
from services.result import Result


class AccountService(AccountRegistration, AccountRename, AccountLifecycle):
    """汇总注册、改名、权限、流量、续期与到期处理，并提供兑换码和账号自助操作。"""

    async def redeem_code(
        self,
        user_id: int,
        code_str: str,
        *,
        media_name: str = "",
        emit_receipt: bool = True,
    ) -> Result:
        """使用注册码或续期码注册或续期
        Args:
            user_id (int): 用户的 Telegram ID
            code_str (str): 注册码或续期码
            media_name: 用注册码开通账号时使用的用户名；没有填写时保留注册码并返回
                ``extra_data`` 为 ``MEDIA_NAME_REQUIRED`` 的结果。
            emit_receipt: 是否通过统一通知管线发射脱敏核销回执。
        """
        claimed = await self.code_repo.try_claim(code_str)
        if not claimed or claimed.used_at is None:
            return Result(False, "无效的注册码或续期码，请检查后重试。")

        # 提取纯值，避免后续 session.commit()/rollback() 导致 ORM 对象过期
        claimed_id = claimed.id
        claimed_used_at = claimed.used_at
        code_type = claimed.type
        code_server_id = claimed.server_id

        try:
            server = await self.server_repo.get_by_id(code_server_id)
            if not server:
                await self.code_repo.release_claim(claimed_id, claimed_used_at)
                return Result(False, "该激活码对应的服务器已失效或被删除，无法使用。")

            if code_type == "signup":
                result = await self.register(
                    user_id, media_name, code_server_id, True, emit_receipt=False
                )
                if result.extra_data == MEDIA_NAME_REQUIRED:
                    label = MEDIA_SERVER_LABELS.get(
                        server.server_type, server.server_type
                    )
                    result.message = (
                        f"这是「{server.name}」（{label}）的注册码，"
                        "请为新账号填写用户名。"
                    )
            elif code_type == "renew":
                result = await self.renew(
                    user_id, code_server_id, False, emit_receipt=False
                )
            else:
                await self.code_repo.release_claim(claimed_id, claimed_used_at)
                return Result(False, "无效的码类型，请联系管理员。")
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.error(
                "激活码兑换异常，释放占用: code_id={}, user_id={}, err={}",
                claimed_id,
                user_id,
                e,
            )
            await self.code_repo.session.rollback()
            await self.code_repo.release_claim(claimed_id, claimed_used_at)
            return Result(False, "兑换过程中发生错误，请稍后重试。")

        if not result.success:
            await self.code_repo.release_claim(claimed_id, claimed_used_at)
            return result

        if emit_receipt:
            fresh_mu = await self.media_repo.get_by_id(
                user_id, code_server_id, fresh=True
            )
            await self._emit_notification(
                SelfActionReceiptPayload(
                    action_type="redeem_code",
                    server_name=server.name,
                    media_name=(
                        fresh_mu.media_name if fresh_mu is not None else media_name
                    ),
                    expires_at=fresh_mu.expires_at if fresh_mu is not None else None,
                    code_kind="signup" if code_type == "signup" else "renew",
                    economy=EffectiveEconomyContext.from_cache(server),
                ),
                user_id=user_id,
                server_id=code_server_id,
                source_key=f"self_redeem_code:{user_id}:{code_server_id}",
            )

        logger.info(
            "激活码兑换成功: code_id={}, type={}, server_id={}, user_id={}, used_at={}",
            claimed_id,
            code_type,
            code_server_id,
            user_id,
            claimed_used_at.isoformat(),
        )
        return result

    async def generate_code(
        self, user_id: int, code_type: str, server_id: int
    ) -> Result:
        """为用户或管理员生成注册码或续期码。

        Args:
            user_id: Telegram 用户 ID。
            code_type: 激活码类型，``signup`` 或 ``renew``。
            server_id: 目标媒体服务器 ID。

        Returns:
            包含生成结果与激活码详情文案的 ``Result`` 对象。

        副作用：非管理员用户需校验总开关与“积分生成激活码”子开关并扣减积分，管理员零成本制码。
        """
        if code_type not in ("signup", "renew"):
            return Result(False, "无效的码类型")

        server = await self.server_repo.get_by_id(server_id)
        if not server or not server.is_enabled:
            return Result(False, "该服务器不存在或已停用。")

        user = await self.telegram_repo.get_or_create(user_id)
        if user.is_admin:
            expires = None
            score = 0
        else:
            # 仅非管理员消耗积分生成激活码时校验总开关与“积分生成激活码”子开关；管理员零消费制码不受阻断
            allowed, reason = self.config_repo.check_points_feature(
                ConfigRepository.KEY_ENABLE_POINTS_GENERATE_CODE
            )
            if not allowed:
                return Result(False, reason)
            expires = server.code_expiry_days
            score = max(
                0, int(await self.telegram_repo.get_renew_score(scope="generate_code"))
            )

        server_name = server.name
        if score > 0 and not await self.telegram_repo.deduct_score_if_sufficient(
            user_id, score, reason=ScoreReason.GENERATE_CODE, detail=server_name
        ):
            return Result(
                False, f"生成失败，您的积分不足，生成码需要 **{score}** 积分。"
            )
        try:
            code = await self.code_repo.create(code_type, expires, server_id)
        except SQLAlchemyError:
            await self.code_repo.session.rollback()
            await self.telegram_repo.update_score(
                user_id, score, reason=ScoreReason.GENERATE_CODE, detail=server_name
            )
            raise

        type_cn = "注册码" if code_type == "signup" else "续期码"
        return Result(
            True,
            TelegramMessage.render_markdown(t"""\
            ✅ **{type_cn}生成成功**

            服务器: `{server_name}`
            代码: `{code.code}`
            过期时间: {format_local(code.expires_at, "%Y-%m-%d")}

            请妥善保管此码，祝您观影愉快！
        """),
        )

    async def _restore_after_reset(
        self, client: MediaService, account: MediaUser, media_info: User
    ) -> Result:
        """新密码生效后恢复登录，成功时返回给用户的说明。

        仅解除安全锁定与多次输错密码造成的锁定；管理员停用、过期封禁、超流停用，以及直接在
        媒体服务器后台停用的账号保持不可用。
        """
        security_locked = account.is_security_locked
        login_locked = client.is_login_locked(media_info)
        is_disabled = bool(media_info.Policy and media_info.Policy.IsDisabled)
        remaining = next(
            (
                text
                for active, text in (
                    (
                        account.is_admin_suspended,
                        "处于管理员停用状态，请联系管理员恢复。",
                    ),
                    (account.is_banned, "处于过期封禁状态，续期后即可使用。"),
                    (
                        account.is_traffic_suspended,
                        "处于超流停用状态，恢复流量额度后即可使用。",
                    ),
                )
                if active
            ),
            "",
        )

        lifted = False
        if not remaining and (login_locked or (security_locked and is_disabled)):
            outcome = await sync_external_disabled_state(
                client,
                media_id=account.media_id,
                target_disabled=False,
                log_context="重置密码解除锁定",
                user_id=account.id,
                server_id=account.server_id,
            )
            if not outcome.ok and is_disabled:
                lock = "安全锁定" if security_locked else "登录锁定"
                return Result(
                    False,
                    f"恢复账号访问失败，账号仍处于{lock}状态，请稍后再次重置密码。",
                )
            lifted = outcome.ok

        if security_locked:
            await self.media_repo.clear_security_lock(account)
        if remaining:
            lead = "安全锁定已解除，但账号仍" if security_locked else "账号仍"
            return Result(True, f"{lead}{remaining}")
        if security_locked:
            return Result(True, "安全锁定已解除，账号可正常使用。请勿改回旧密码。")
        if lifted:
            return Result(
                True,
                "登录锁定已解除，请用新密码登录。其他设备上保存的旧密码也要更新，"
                "否则可能再次被锁定。",
            )
        if login_locked:
            # 账号没有被停用，服务器稍后会自行解除锁定，新密码仍然有效
            return Result(True, "如果提示账号被锁定，请等几分钟再用新密码登录。")
        if is_disabled:
            return Result(
                True,
                "账号已在媒体服务器上被停用，重置密码不会恢复，请联系管理员。",
            )
        return Result(True, "请尽快登录并修改密码，祝您观影愉快！")

    async def forget_password(
        self, user_id: int, server_id: int, *, emit_receipt: bool = True
    ) -> Result:
        """重置密码，并解除安全锁定和多次输错密码造成的登录锁定

        恢复访问失败时保持锁定，用户再次重置密码即可重试；账号另有停用原因时保持禁用。

        Args:
            user_id (int): 用户的 Telegram ID
            server_id (int): 目标媒体服务器 ID
            emit_receipt: 是否通过统一通知管线发射脱敏安全操作回执
        """
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            media_user = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if media_user is None:
                return Result(False, "您尚未注册，请先注册后再重置密码。")

            client = self.media_clients.get(server_id)
            if not client:
                return Result(False, "服务器连接失败。")

            media_info, _ = await self._fetch_external_user(client, media_user.media_id)
            if media_info is None:
                return Result(False, "操作失败，无法获取您的账户信息，请联系管理员。")

            try:
                passwd = await client.post_password(media_user.media_id)
            except HTTPError:
                return Result(False, "请稍后重试或寻求管理员帮助")

            restored = await self._restore_after_reset(client, media_user, media_info)
            if not restored.success:
                return restored
            note = restored.message
            media_name = media_user.media_name

        # 锁定已解除，再次被锁定时应重新通知
        forget_login_locked(self.app, user_id, server_id)
        server = await self.server_repo.get_by_id(server_id, fresh=True)
        if emit_receipt:
            await self._emit_notification(
                SelfActionReceiptPayload(
                    action_type="reset_password",
                    server_name=(
                        server.name if server is not None else f"Server {server_id}"
                    ),
                    media_name=media_name,
                    economy=EffectiveEconomyContext.from_cache(server),
                ),
                user_id=user_id,
                server_id=server_id,
                source_key=f"self_reset_password:{user_id}:{server_id}",
            )
        login_info = (
            render_login_info(server, media_name, passwd)
            if server is not None
            else TelegramMessage.render_markdown(t"密码: `{passwd}`")
        )
        return Result(
            True,
            TelegramMessage.render_markdown(t"""\
                🔑 **密码重置成功！**

                {login_info:raw}

                {note}
            """),
        )

    async def delete_account(self, user_id: int, server_id: int) -> Result:
        """成员自行删除账号，或解除绑定的服务器管理员账号。

        Args:
            user_id (int): 用户的 Telegram ID
            server_id (int): 目标媒体服务器 ID
        """
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            media_user = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if media_user is None:
                return Result(False, "未找到该账户")

            if media_user.is_admin_bound and media_user.is_security_locked:
                return Result(
                    False, "该管理员账号的密码已因安全锁定被更换，请先重置密码再解绑。"
                )
            # 否则删除后重新注册，就能绕过停用
            if media_user.is_admin_suspended:
                return Result(False, "账号已被管理员停用，不能自行删除，请联系管理员。")
            if media_user.is_traffic_suspended:
                return Result(False, "账号因流量超额停用，恢复流量额度后才能删除。")

            client = self.media_clients.get(server_id)
            if client is None and not media_user.is_admin_bound:
                return Result(False, "服务器连接失败。")

            outcome = await delete_external_account(client, media_user)
            if outcome is None:
                return Result(False, "账户删除失败，请联系管理员。")

            await self.media_repo.delete(media_user)
            remove_account_lifecycle_jobs(self._get_scheduler(), user_id, server_id)
            if outcome == "unbound":
                return Result(True, "已解除绑定，媒体服务器上的管理员账号不受影响。")
            return Result(True, "账户已成功删除。")

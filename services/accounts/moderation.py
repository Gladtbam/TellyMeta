"""管理员停用、恢复与解锁单个媒体账号。"""

import asyncio
from collections.abc import Sequence
from typing import Literal

from httpx2 import HTTPError
from loguru import logger

from core.media_utils import get_account_lock
from core.time_utils import format_local
from models.orm import MediaUser
from models.schemas import ServerBlock
from services.accounts.base import AccountBase
from services.accounts.login_lock import forget_login_locked
from services.external_accounts import (
    compute_external_disabled_state,
    sync_external_disabled_state,
)
from services.job_schedule import schedule_account_lifecycle_jobs
from services.notification_renderer import AdminUserActionPayload
from services.result import Result

# 用户卡片等待服务器返回账号状态的上限，超时则不显示该状态
_STATE_CHECK_TIMEOUT_SECONDS = 3.0

_NOT_FOUND = Result(False, "未找到该媒体账号，可能已被删除。")


def describe_restrictions(account: MediaUser) -> list[str]:
    """列出除管理员停用外仍使账号不可用的原因及解除方法。"""
    if account.is_admin_bound:
        return []
    return [
        text
        for active, text in (
            (account.is_security_locked, "安全锁定中，需用户重置密码"),
            (account.is_banned, "已过期封禁，需续期或延长有效期"),
            (account.is_traffic_suspended, "已超流停用，需调整流量"),
        )
        if active
    ]


class AccountModeration(AccountBase):
    """管理员对单个媒体账号的停用与恢复。

    先更新媒体服务器再保存本地状态：服务器未连接或拒绝时不做任何更改，管理员可直接重试。
    """

    async def suspend(
        self, user_id: int, server_id: int, *, operator_name: str, reason: str = ""
    ) -> Result:
        """停用账号并通知用户；有效期照常计算，只能由管理员恢复。"""
        async with get_account_lock(user_id, server_id):
            account = await self._load(user_id, server_id)
            if account is None:
                return _NOT_FOUND
            if account.is_admin_bound:
                return Result(False, "该账号是绑定的服务器管理员账号，不能停用。")
            if account.is_admin_suspended:
                return Result(False, "该账号已被停用，无需重复操作。")
            error = await self._sync(account, disabled=True)
            if error:
                return Result(False, error)
            account.is_admin_suspended = True
            await self.media_repo.session.commit()
            media_name = account.media_name

        await self._notify(
            "suspend", user_id, server_id, media_name, operator_name, reason
        )
        return Result(True, f"已停用 {media_name}，用户无法登录和播放。")

    async def restore(
        self,
        user_id: int,
        server_id: int,
        *,
        operator_name: str,
        extend_days: int | None = None,
        reason: str = "",
    ) -> Result:
        """解除管理员停用；账号已过期时可同时延长有效期以解封。

        安全锁定与超流停用不在此解除，仍存在时账号保持不可用，并在结果中说明。
        """
        notes: list[str] = []
        async with get_account_lock(user_id, server_id):
            account = await self._load(user_id, server_id)
            if account is None:
                return _NOT_FOUND
            is_expired = not account.is_admin_bound and (
                account.is_banned or account.expires_at <= self._now()
            )
            extend = is_expired and extend_days is not None
            if not account.is_admin_suspended and not extend:
                if is_expired:
                    return Result(False, "该账号已过期，请填写要延长的天数。")
                remaining = describe_restrictions(account)
                return Result(
                    False,
                    f"该账号{remaining[0]}。" if remaining else "该账号没有被停用。",
                )

            if not compute_external_disabled_state(
                is_banned=account.is_banned and not extend,
                is_traffic_suspended=bool(account.is_traffic_suspended),
                is_security_locked=account.is_security_locked,
                is_admin_suspended=False,
            ):
                error = await self._sync(account, disabled=False)
                if error:
                    return Result(False, error)

            account.is_admin_suspended = False
            if extend and extend_days is not None:
                account = await self.media_repo.extend_expiry(account, extend_days)
                schedule_account_lifecycle_jobs(self._get_scheduler(), account)
                notes.append(
                    f"有效期延长 {extend_days} 天，至 {format_local(account.expires_at, '%Y-%m-%d %H:%M')}"
                )
            else:
                await self.media_repo.session.commit()
            media_name = account.media_name
            remaining = describe_restrictions(account)

        if remaining:
            notes.append(f"账号仍不可用：{'；'.join(remaining)}")
        await self._notify(
            "restore",
            user_id,
            server_id,
            media_name,
            operator_name,
            "。".join(filter(None, [reason.strip(), *notes])),
        )
        return Result(True, "。".join([f"已恢复 {media_name}", *notes]) + "。")

    async def unlock(
        self, user_id: int, server_id: int, *, operator_name: str
    ) -> Result:
        """解除媒体服务器自行施加的停用（如多次输错密码）；存在本地停用原因时拒绝。"""
        async with get_account_lock(user_id, server_id):
            account = await self._load(user_id, server_id)
            if account is None:
                return _NOT_FOUND
            if account.is_admin_suspended:
                return Result(False, "该账号已被管理员停用，请改用「恢复账号」。")
            remaining = describe_restrictions(account)
            if remaining:
                return Result(False, f"该账号{remaining[0]}。")
            error = await self._sync(account, disabled=False)
            if error:
                return Result(False, error)
            media_name = account.media_name

        forget_login_locked(self.app, user_id, server_id)
        await self._notify(
            "restore",
            user_id,
            server_id,
            media_name,
            operator_name,
            "已解除媒体服务器的登录锁定",
        )
        return Result(True, f"已解除 {media_name} 的锁定，用户可以重新登录。")

    async def find_server_blocks(
        self, accounts: Sequence[MediaUser], *, release_session: bool = False
    ) -> dict[int, ServerBlock]:
        """按服务器 ID 返回本地状态正常、却在媒体服务器上被停用的账号及其原因。

        区分多次输错密码造成的锁定与直接在服务器后台停用；查询失败的服务器不计入。

        Args:
            accounts: 要查询的账号。
            release_session: 为 ``True`` 时请求媒体服务器期间不占用数据库连接，此后不能再使用
                会话中已读取的对象。
        """

        async def get_block(server_id: int, media_id: str) -> ServerBlock | None:
            client = self.media_clients.get(server_id)
            if client is None:
                return None
            try:
                async with asyncio.timeout(_STATE_CHECK_TIMEOUT_SECONDS):
                    user = await client.get_user_info(media_id)
            except (HTTPError, TimeoutError, ValueError, RuntimeError) as exc:
                logger.debug("查询服务器 {} 的账号状态失败: {}", server_id, exc)
                return None
            if user is None or user.Policy is None or not user.Policy.IsDisabled:
                return None
            return "login_locked" if client.is_login_locked(user) else "disabled"

        targets = [
            (account.server_id, account.media_id)
            for account in accounts
            if not account.is_admin_suspended and not describe_restrictions(account)
        ]
        if release_session:
            await self.media_repo.end_clean_read_tx()
        blocks = await asyncio.gather(*(get_block(*item) for item in targets))
        return {
            server_id: block
            for (server_id, _), block in zip(targets, blocks, strict=True)
            if block is not None
        }

    async def _load(self, user_id: int, server_id: int) -> MediaUser | None:
        await self.media_repo.end_clean_read_tx()
        return await self.media_repo.get_by_id(user_id, server_id, fresh=True)

    async def _sync(self, account: MediaUser, *, disabled: bool) -> str:
        """更新媒体服务器上的停用状态，成功时返回空字符串，失败时返回说明。"""
        outcome = await sync_external_disabled_state(
            self.media_clients.get(account.server_id),
            media_id=account.media_id,
            target_disabled=disabled,
            log_context="管理员停用账号" if disabled else "管理员恢复账号",
            user_id=account.id,
            server_id=account.server_id,
        )
        if outcome.ok:
            return ""
        if outcome.missing_client:
            return "媒体服务器未连接，未做任何更改，请稍后重试。"
        if outcome.not_found:
            return "媒体服务器上已没有这个账号，未做任何更改。"
        return "媒体服务器没有响应或拒绝了操作，未做任何更改，请稍后重试。"

    async def _notify(
        self,
        action: Literal["suspend", "restore"],
        user_id: int,
        server_id: int,
        media_name: str,
        operator_name: str,
        reason: str,
    ) -> None:
        server = await self.server_repo.get_by_id(server_id)
        await self._emit_notification(
            AdminUserActionPayload(
                action_type=action,
                target_user_id=user_id,
                target_user_name=await self._safe_resolve_user_name(user_id),
                operator_name=operator_name,
                server_name=server.name if server else None,
                media_name=media_name,
                reason=reason,
            ),
            user_id=user_id,
            server_id=server_id,
            source_key=f"account_{action}:{user_id}:{server_id}",
        )

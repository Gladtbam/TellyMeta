"""媒体服务器管理员账号绑定。

安装 Emby/Jellyfin 时创建的管理员账号不经 Bot 注册，绑定后才能使用重置密码、求片等自助功能，
并纳入一键安全锁定。绑定账号长期有效，解绑或清理用户时绝不删除外部账号。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from httpx2 import HTTPError
from loguru import logger
from sqlalchemy.exc import IntegrityError

from core.media_utils import get_account_lock, media_ids_match
from core.scheduler_jobs import schedule_account_lifecycle_jobs
from models.orm import MEDIA_SERVER_TYPES
from models.schemas import MediaAdminAccountDto
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.account_service import AccountService
from services.notification_renderer import AdminUserActionPayload
from services.notification_service import emit_notification_safely
from services.user_service import Result

if TYPE_CHECKING:
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession


class AdminBindingService:
    """媒体服务器管理员账号的查询、绑定与解绑。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.media_repo = MediaRepository(session)
        self.server_repo = ServerRepository(session)

    async def _list_external_admins(self, server_id: int) -> list[tuple[str, str]]:
        """返回外部管理员账号的 ``(media_id, 用户名)`` 列表。

        Raises:
            ValueError: 服务器不可用或读取失败，消息可直接展示给用户。
        """
        server = await self.server_repo.get_by_id(server_id)
        if server is None or server.server_type not in MEDIA_SERVER_TYPES:
            raise ValueError("仅 Emby/Jellyfin 媒体服务器支持绑定管理员账号。")
        client = getattr(self.app.state, "media_clients", {}).get(server_id)
        if client is None:
            raise ValueError("服务器未连接或已停用，无法读取管理员账号。")
        try:
            users = await client.list_users()
        except (HTTPError, ValueError) as exc:
            logger.error("读取服务器 {} 的用户列表失败: {}", server.name, exc)
            raise ValueError("读取媒体服务器用户列表失败，请检查服务器连接。") from exc
        return [
            (str(user.Id), str(user.Name))
            for user in users
            if user.Policy is not None and user.Policy.IsAdministrator
        ]

    async def list_accounts(self, server_id: int) -> list[MediaAdminAccountDto]:
        """列出服务器上的管理员账号及其绑定情况，已绑定但外部不再是管理员的账号也会列出。

        Raises:
            ValueError: 服务器不可用或读取失败，消息可直接展示给用户。
        """
        admins = await self._list_external_admins(server_id)
        local = await self.media_repo.get_all_by_server_id(server_id)
        accounts = []
        matched: set[int] = set()
        for media_id, name in admins:
            owner = next(
                (mu for mu in local if media_ids_match(mu.media_id, media_id)), None
            )
            if owner is not None:
                matched.add(owner.id)
            accounts.append(
                MediaAdminAccountDto(
                    media_id=media_id,
                    media_name=name,
                    owner_id=owner.id if owner is not None else None,
                    is_admin_bound=owner is not None and owner.is_admin_bound,
                )
            )
        accounts.extend(
            MediaAdminAccountDto(
                media_id=mu.media_id,
                media_name=mu.media_name,
                owner_id=mu.id,
                is_admin_bound=True,
            )
            for mu in local
            if mu.is_admin_bound and mu.id not in matched
        )
        return accounts

    async def bind(
        self, user_id: int, server_id: int, media_id: str, *, operator_name: str
    ) -> Result:
        """将媒体服务器管理员账号绑定到发起操作的管理员本人。

        Args:
            user_id: 发起操作的管理员 Telegram ID。
            server_id: 目标媒体服务器 ID。
            media_id: 外部管理员账号 ID。
            operator_name: 用于审计通知的管理员显示名称。
        """
        try:
            admins = await self._list_external_admins(server_id)
        except ValueError as exc:
            return Result(False, str(exc))
        target = next((a for a in admins if media_ids_match(a[0], media_id)), None)
        if target is None:
            return Result(False, "目标账号不存在，或不是该服务器的管理员账号。")
        media_id, media_name = target

        await TelegramRepository(self.session).get_or_create(user_id)
        async with get_account_lock(user_id, server_id):
            own = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if own is not None:
                return Result(
                    False,
                    f"您在该服务器已有账号「{own.media_name}」，每人每台服务器只能关联一个账号，请先注销或解绑后再试。",
                )
            local = await self.media_repo.get_all_by_server_id(server_id)
            if any(media_ids_match(mu.media_id, media_id) for mu in local):
                return Result(False, "该账号已关联其他用户，请先解绑。")
            try:
                account = await self.media_repo.create_admin_binding(
                    user_id, server_id, media_id, media_name
                )
            except IntegrityError:
                await self.session.rollback()
                return Result(False, "该账号已关联其他用户，请先解绑。")
            schedule_account_lifecycle_jobs(
                getattr(self.app.state, "scheduler", None), account
            )

        await self._audit(
            user_id, server_id, media_name, operator_name, "绑定媒体服务器管理员账号"
        )
        return Result(True, f"已绑定管理员账号「{media_name}」。")

    async def unbind(
        self, owner_id: int, server_id: int, *, operator_name: str
    ) -> Result:
        """解除管理员账号绑定，外部账号保持不变。"""
        account = await self.media_repo.get_by_id(owner_id, server_id)
        if account is None or not account.is_admin_bound:
            return Result(False, "未找到该管理员账号绑定。")
        media_name = account.media_name
        result = await AccountService(self.app, self.session).delete_account(
            owner_id, server_id
        )
        if result.success:
            await self._audit(
                owner_id,
                server_id,
                media_name,
                operator_name,
                "解绑媒体服务器管理员账号",
            )
        return result

    async def _audit(
        self,
        owner_id: int,
        server_id: int,
        media_name: str,
        operator_name: str,
        reason: str,
    ) -> None:
        server = await self.server_repo.get_by_id(server_id)
        await emit_notification_safely(
            self.app,
            AdminUserActionPayload(
                action_type="other",
                target_user_id=owner_id,
                operator_name=operator_name,
                server_name=server.name if server is not None else None,
                media_name=media_name,
                reason=reason,
            ),
            user_id=owner_id,
            server_id=server_id,
            source_key=f"admin_binding:{owner_id}:{server_id}",
            session=self.session,
        )

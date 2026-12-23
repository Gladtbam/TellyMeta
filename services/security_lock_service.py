"""一键安全锁定：停用全部媒体账号，仅能由用户重置密码解除。

锁定状态先整体落库再逐个同步到外部媒体服务器，因此执行中断、服务器离线时不会遗漏账号，
未完成的部分由定时任务持续重试；解除逻辑见 ``AccountService.forget_password``。
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from httpx2 import HTTPError, HTTPStatusError
from loguru import logger

from core.database import async_session
from core.media_utils import expand_media_id_candidates, get_account_lock
from core.task_utils import create_background_task
from core.time_utils import utc_now
from models.orm import MEDIA_SERVER_TYPES
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from services.notification_renderer import (
    SecurityLockedPayload,
    SecurityLockSummaryPayload,
)
from services.notification_service import emit_notification_safely
from services.user_service import Result

if TYPE_CHECKING:
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession

    from services.media_service import MediaService

# 同时执行锁定的账号数，避免瞬时请求压垮媒体服务器
_LOCK_CONCURRENCY = 8


@dataclass(frozen=True, slots=True)
class SecurityLockStatus:
    """媒体账号安全锁定概况

    Attributes:
        total: 媒体账号总数。
        locked: 处于安全锁定、尚未重置密码的账号数。
        pending: 外部媒体服务器尚未完成停用的账号数。
    """

    total: int
    locked: int
    pending: int


class SecurityLockService:
    """安全锁定的发起与状态查询。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.media_repo = MediaRepository(session)

    async def get_status(self) -> SecurityLockStatus:
        """返回当前安全锁定概况。"""
        total, locked, pending = await self.media_repo.count_security_locks()
        return SecurityLockStatus(total=total, locked=locked, pending=pending)

    async def lock_all(self, *, operator_name: str) -> Result:
        """锁定全部媒体账号并通知用户，外部停用在后台执行。

        重复执行会锁定期间已解锁或新增的账号，并对仍处于锁定的账号重新停用一次，
        但不会重复通知后者。

        Args:
            operator_name: 发起操作的管理员显示名称。
        """
        accounts = await self.media_repo.lock_all_accounts(utc_now())
        logger.warning(
            "管理员 {} 发起一键安全锁定，新锁定 {} 个媒体账号",
            operator_name,
            len(accounts),
        )
        # 停用账号最紧急，先于通知启动
        create_background_task(_enforce_and_report(self.app, operator_name))
        await self._notify_users(accounts)

        status = await self.get_status()
        if status.total == 0:
            return Result(True, "当前没有媒体账号，无需锁定。")
        return Result(
            True,
            f"已锁定全部 {status.total} 个媒体账号，正在媒体服务器上逐个停用，完成后将发送结果通知。",
        )

    async def _notify_users(self, accounts: list[tuple[int, int, str]]) -> None:
        servers = {s.id: s.name for s in await ServerRepository(self.session).get_all()}
        by_user: dict[int, list[str]] = defaultdict(list)
        for user_id, server_id, media_name in accounts:
            server_name = servers.get(server_id, f"Server {server_id}")
            by_user[user_id].append(f"{server_name} / {media_name}")
        for user_id, labels in by_user.items():
            await emit_notification_safely(
                self.app,
                SecurityLockedPayload(accounts=labels),
                user_id=user_id,
                source_key=f"security_locked:{user_id}",
                session=self.session,
            )


def _get_client(
    app: FastAPI, server_id: int
) -> MediaService[Any, Any, Any, Any] | None:
    return getattr(app.state, "media_clients", {}).get(server_id)


async def _enforce_account(app: FastAPI, user_id: int, server_id: int) -> bool:
    """在外部媒体服务器停用单个待锁定账号，返回是否已无需重试。"""
    client = _get_client(app, server_id)
    if client is None:
        return False
    async with async_session() as session, get_account_lock(user_id, server_id):
        account = await MediaRepository(session).get_by_id(
            user_id, server_id, fresh=True
        )
        if account is None or not account.security_lock_pending:
            return True
        # 结束读事务，避免外部请求期间占用数据库快照
        await session.commit()
        if account.is_security_locked:
            try:
                await client.lock_user(account.media_id)
            except (HTTPError, ValueError) as exc:
                not_found = (
                    isinstance(exc, HTTPStatusError) and exc.response.status_code == 404
                )
                if not not_found:
                    logger.error(
                        "安全锁定停用外部账号失败，稍后重试: user_id={}, server_id={}, media_id={}, err={}",
                        user_id,
                        server_id,
                        account.media_id,
                        exc,
                    )
                    return False
        account.security_lock_pending = False
        await session.commit()
        return True


async def enforce_pending_security_locks(app: FastAPI) -> tuple[int, int]:
    """将尚未生效的安全锁定同步到外部媒体服务器。

    Returns:
        ``(已完成数, 仍待重试数)``。
    """
    async with async_session() as session:
        pairs = await MediaRepository(session).list_pending_security_locks()
    if not pairs:
        return 0, 0

    semaphore = asyncio.Semaphore(_LOCK_CONCURRENCY)

    async def _run(user_id: int, server_id: int) -> bool:
        async with semaphore:
            try:
                return await _enforce_account(app, user_id, server_id)
            except Exception:  # pylint: disable=broad-exception-caught
                # 单个账号的意外错误不得中断其余账号的锁定
                logger.exception(
                    "安全锁定账号异常: user_id={}, server_id={}", user_id, server_id
                )
                return False

    done = sum(await asyncio.gather(*(_run(uid, sid) for uid, sid in pairs)))
    return done, len(pairs) - done


async def _find_unmanaged_accounts(app: FastAPI) -> tuple[list[str], list[str]]:
    """找出媒体服务器上未绑定 Telegram 用户且仍可登录的账号。

    Returns:
        ``(未受控账号描述, 无法核对的服务器名称)``。
    """
    unmanaged: list[str] = []
    unchecked: list[str] = []
    async with async_session() as session:
        servers = [
            (s.id, s.name)
            for s in await ServerRepository(session).get_all()
            if s.server_type in MEDIA_SERVER_TYPES
        ]
        known = {
            server_id: {
                candidate
                for account in await MediaRepository(session).get_all_by_server_id(
                    server_id
                )
                for candidate in expand_media_id_candidates(account.media_id)
            }
            for server_id, _ in servers
        }
    for server_id, server_name in servers:
        client = _get_client(app, server_id)
        try:
            users = await client.list_users() if client is not None else None
        except (HTTPError, ValueError) as exc:
            logger.warning("获取服务器 {} 的用户列表失败: {}", server_name, exc)
            users = None
        if users is None:
            unchecked.append(server_name)
            continue
        for user in users:
            if str(user.Id) in known[server_id]:
                continue
            if user.Policy is not None and user.Policy.IsDisabled:
                continue
            is_admin = user.Policy is not None and user.Policy.IsAdministrator
            suffix = "（服务器管理员）" if is_admin else ""
            unmanaged.append(f"{server_name} / {user.Name}{suffix}")
    return unmanaged, unchecked


async def _enforce_and_report(app: FastAPI, operator_name: str) -> None:
    """执行外部停用，并向管理员汇报结果与未受控账号。"""
    done, pending = await enforce_pending_security_locks(app)
    unmanaged, unchecked = await _find_unmanaged_accounts(app)
    logger.warning(
        "一键安全锁定执行完成: 已停用={}, 待重试={}, 未受控账号={}",
        done,
        pending,
        len(unmanaged),
    )
    await emit_notification_safely(
        app,
        SecurityLockSummaryPayload(
            operator_name=operator_name,
            locked_count=done,
            pending_count=pending,
            unmanaged_accounts=unmanaged,
            unchecked_servers=unchecked,
        ),
        source_key="security_lock_summary",
    )

"""媒体账号服务的公共部分：仓储、通知与外部账号查询。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import FastAPI
from httpx2 import HTTPError, HTTPStatusError
from sqlalchemy.ext.asyncio.session import AsyncSession

from clients.media_service import MediaService
from core.time_utils import to_utc, utc_now
from models.orm import ServerInstance
from models.protocols import User
from repositories.code_repo import CodeRepository
from repositories.config_repo import ConfigRepository
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.accounts.blocked_names import find_blocked_reason
from services.notification_renderer import NotificationPayload
from services.notification_service import emit_notification_safely
from services.traffic_service import flush_app_traffic


@dataclass(frozen=True, slots=True)
class PendingNotification:
    """锁内事务提交后待在账号互斥锁外发射的通知载体。"""

    payload: NotificationPayload
    user_id: int
    server_id: int
    source_key: str = ""


# 绑定的服务器管理员账号不参与续期、流量与权限管控
ADMIN_BOUND_REJECTION = (
    "该账号是绑定的服务器管理员账号，长期有效且不受限制，无需此操作。"
)


def split_ids(raw: str | None) -> list[str]:
    """解析以 ``|`` 分隔保存的媒体库 ID 列表。"""
    return [part for part in (raw or "").split("|") if part]


class AccountBase:
    """媒体账号各项业务共用的依赖与工具方法。"""

    def __init__(
        self,
        app: FastAPI,
        session: AsyncSession,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """初始化媒体账号业务服务

        Args:
            app: FastAPI 应用实例，用于读取运行期媒体客户端映射
            session: 异步数据库会话
            clock: 可选的当前时间提供器，便于确定性测试自然月周期推算
        """
        self.app = app
        self.config_repo = ConfigRepository(session)
        self.telegram_repo = TelegramRepository(session)
        self.code_repo = CodeRepository(session)
        self.media_repo = MediaRepository(session)
        self.server_repo = ServerRepository(session)
        self.media_clients: dict[int, MediaService] = app.state.media_clients
        self._now: Callable[[], datetime] = (
            (lambda: to_utc(clock())) if clock is not None else utc_now
        )

    @staticmethod
    def _get_server_expiry_months(server: ServerInstance) -> int:
        """获取服务器配置的有效自然月数，非正整数时回退至默认 1 个月"""
        return max(1, server.registration_expiry_months)

    def _find_blocked_reason(self, user_id: int, name: str) -> str:
        """返回该用户不能使用这个用户名的原因；Bot 管理员不受名单限制。"""
        if user_id in self.app.state.admin_ids:
            return ""
        return find_blocked_reason(name)

    def _get_scheduler(self) -> Any:
        """安全获取挂载在 ``app.state`` 上的 APScheduler 调度器实例（未配置时返回 ``None``）"""
        return getattr(getattr(self.app, "state", None), "scheduler", None)

    async def _emit_notification(
        self,
        payload: NotificationPayload,
        *,
        user_id: int | None = None,
        server_id: int | None = None,
        source_key: str | None = None,
        skip_inbox_fallback: bool = False,
    ) -> None:
        """通过统一通知管线异步入队发射事件（绝不在账号锁内执行）。

        调用时业务事务均已提交，因此发射失败只记录日志，避免上层误判为业务失败而回滚或重试。
        """
        await emit_notification_safely(
            self.app,
            payload,
            user_id=user_id,
            server_id=server_id,
            source_key=source_key,
            skip_inbox_fallback=skip_inbox_fallback,
            session=self.media_repo.session,
        )

    async def _flush_pending_notifications(
        self, pending_notifications: list[PendingNotification]
    ) -> None:
        """在账号互斥锁外依次发射已提交事务产生的延迟通知并清空队列。"""
        if not pending_notifications:
            return
        queued = list(pending_notifications)
        pending_notifications.clear()
        for item in queued:
            await self._emit_notification(
                item.payload,
                user_id=item.user_id,
                server_id=item.server_id,
                source_key=item.source_key,
            )

    async def _fetch_external_user(
        self, client: MediaService, media_id: str
    ) -> tuple[User | None, bool]:
        """向媒体服务器查询外部用户信息并返回 ``(User | None, is_retryable)``

        Args:
            client: 媒体服务器客户端适配器
            media_id: 外部媒体账号 ID

        Returns:
            查询成功返回 ``(User, False)``；失败时返回 ``(None, is_retryable)``，
            其中 HTTP 404 表示外部账号已不存在（不可重试），其余通信异常为可重试故障
        """
        try:
            media_info = await client.get_user_info(media_id)
        except HTTPStatusError as e:
            # 外部返回 404 说明账号已不存在，无需阻止后续过期封禁的 404 本地清理流程
            return None, e.response.status_code != 404
        except HTTPError, ValueError:
            return None, True
        if not isinstance(media_info, User):
            return None, True
        return media_info, False

    async def flush_pending_traffic(self) -> None:
        """在执行账期重置、切换流量开关或管理员调额前尽力将内存中的在途流量增量刷盘。"""
        await flush_app_traffic(self.app)

"""超流停用的统一解除逻辑，供续期、账期重置、流量包兑换与社区奖励共用。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from services.external_accounts import (
    ExternalDisableSyncResult,
    compute_external_disabled_state,
    sync_external_disabled_state,
)
from services.job_schedule import clear_traffic_unsuspend_job

if TYPE_CHECKING:
    from collections.abc import Mapping

    from models.orm import MediaUser, ServerInstance


class SuspensionStatus(StrEnum):
    """解除超流停用的处理结果"""

    CLEARED = "cleared"
    NOT_SUSPENDED = "not_suspended"
    SERVER_DISABLED = "server_disabled"
    RETRYABLE_ERROR = "retryable_error"


@dataclass(frozen=True, slots=True)
class SuspensionRelease:
    """解除超流停用的结果

    Attributes:
        status: 处理结果。
        external: 外部媒体服务器的同步结果；未发起外部请求时为 ``None``。
    """

    status: SuspensionStatus
    external: ExternalDisableSyncResult | None = None

    @property
    def cleared(self) -> bool:
        """超流停用标记是否已在本次调用中清除。"""
        return self.status == SuspensionStatus.CLEARED

    @property
    def restored(self) -> bool:
        """外部账号是否在本次调用中恢复可用（过期封禁或安全锁定中的账号仅清标记，不算恢复）。"""
        return self.cleared and self.external is not None


async def release_traffic_suspension_locked(
    account: MediaUser,
    server: ServerInstance | None,
    *,
    media_clients: Mapping[int, Any],
    scheduler: Any,
    log_context: str,
    treat_404_as_synced: bool = True,
) -> SuspensionRelease:
    """在账号锁内清除超流停用标记，并在账号无其他禁用原因时恢复外部账号，提交由调用方负责。

    若账号同时处于过期封禁或安全锁定，仅清除 ``is_traffic_suspended`` 而绝不唤醒外部账号（ADR-0002）；
    否则仅在外部媒体服务器恢复成功后才清除标记。

    Args:
        account: 锁内强制刷新的媒体账号。
        server: 锁内强制刷新的服务器实例。
        media_clients: 服务器 ID 到媒体客户端的映射。
        scheduler: 调度器实例，用于清理已无必要的延迟重试任务。
        log_context: 同步外部状态时的中文日志上下文说明。
        treat_404_as_synced: 外部账号已不存在时是否仍视为解除成功。
    """
    uid, sid = int(account.id), int(account.server_id)
    if not account.is_traffic_suspended:
        clear_traffic_unsuspend_job(scheduler, uid, sid)
        return SuspensionRelease(SuspensionStatus.NOT_SUSPENDED)

    external: ExternalDisableSyncResult | None = None
    if not compute_external_disabled_state(
        is_banned=bool(account.is_banned),
        is_traffic_suspended=False,
        is_security_locked=account.is_security_locked,
        is_admin_suspended=bool(account.is_admin_suspended),
    ):
        if server is None or not server.is_enabled:
            # 已停用或已下线服务器不再保留运行期客户端，跳过外部通信以避免产生无效告警
            return SuspensionRelease(SuspensionStatus.SERVER_DISABLED)
        external = await sync_external_disabled_state(
            media_clients.get(sid),
            media_id=account.media_id,
            target_disabled=False,
            treat_404_as_synced=treat_404_as_synced,
            log_context=log_context,
            user_id=uid,
            server_id=sid,
        )
        if not external.ok:
            return SuspensionRelease(SuspensionStatus.RETRYABLE_ERROR, external)

    account.is_traffic_suspended = False
    clear_traffic_unsuspend_job(scheduler, uid, sid)
    return SuspensionRelease(SuspensionStatus.CLEARED, external)

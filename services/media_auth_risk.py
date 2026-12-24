"""媒体服务器登录失败次数统计与风险告警。"""

from collections import deque
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.orm import ServerInstance
from services.login_alert_service import LoginAlertService
from services.notification_renderer import (
    MediaAuthRiskPayload,
)
from services.notification_service import (
    NotificationService,
    emit_notification_safely,
)

_AUTH_RISK_THRESHOLD = 3
_AUTH_RISK_WINDOW_MINUTES = 5


async def record_media_auth_failure(
    app: Any,
    *,
    server_instance: ServerInstance,
    server_name: str,
    username: str,
    remote_ip: str,
    client_name: str,
    device_name: str,
    notify_service: NotificationService,
    session: AsyncSession,
) -> None:
    """按 5 分钟滑动窗口聚合媒体服登录失败次数，达到 >=3 次阈值后触发风控告警。"""
    state = getattr(app, "state", None)
    if state is None:
        return
    cache: dict[tuple[int, str], deque[datetime]] | None = getattr(
        state, "media_auth_failures", None
    )
    if cache is None:
        cache = {}
        state.media_auth_failures = cache

    now = utc_now()
    cutoff = now - timedelta(minutes=_AUTH_RISK_WINDOW_MINUTES)

    buckets: list[tuple[int, str]] = []
    clean_user = username.strip().lower()
    clean_ip = remote_ip.strip()
    if clean_user:
        buckets.append((server_instance.id, f"user:{clean_user}"))
    if clean_ip:
        buckets.append((server_instance.id, f"ip:{clean_ip}"))
    if not buckets:
        buckets.append((server_instance.id, "unknown"))

    max_count = 0
    for key in buckets:
        window_q = cache.setdefault(key, deque())
        while window_q and window_q[0] < cutoff:
            window_q.popleft()
        window_q.append(now)
        if len(window_q) > max_count:
            max_count = len(window_q)

    # 控制内存上限：顺手清理过期空桶
    if len(cache) > 512:
        stale_keys = [k for k, dq in cache.items() if not dq or dq[-1] < cutoff]
        for k in stale_keys:
            cache.pop(k, None)

    if max_count >= _AUTH_RISK_THRESHOLD:
        identity = clean_ip or clean_user or "unknown"
        status, buttons = await LoginAlertService(app, session).for_failed_logins(
            server_instance.id, username
        )
        await emit_notification_safely(
            notify_service.app,
            MediaAuthRiskPayload(
                server_name=server_name,
                username=username,
                client_name=client_name,
                device_name=device_name,
                remote_ip=remote_ip,
                failure_count=max_count,
                window_minutes=_AUTH_RISK_WINDOW_MINUTES,
                account_status=status,
                buttons=buttons,
            ),
            server_id=server_instance.id,
            source_key=f"media_auth_risk:{server_instance.id}:{identity}",
            session=session,
        )

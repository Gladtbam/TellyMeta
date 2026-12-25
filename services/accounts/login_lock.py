"""账号因多次输错密码被媒体服务器锁定时，提醒账号本人可以自行解除。"""

from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.events import NotificationEvent
from services.notification_renderer import LoginLockedPayload
from services.notification_service import NotificationService, emit_notification_safely

# Emby 的锁定很快自行解除，有人持续猜测密码时会反复触发，因此限制提醒频率
_REMINDER_INTERVAL = timedelta(hours=24)


def _reminder_key(user_id: int, server_id: int) -> tuple[str, str]:
    return NotificationEvent.LOGIN_LOCKED.value, f"login_locked:{user_id}:{server_id}"


async def remind_login_locked(
    app: Any,
    payload: LoginLockedPayload,
    *,
    user_id: int,
    server_id: int,
    session: AsyncSession,
) -> None:
    """私聊提醒账号本人；解除锁定前，24 小时内只提醒一次。"""
    runtime = NotificationService(app).runtime
    key = _reminder_key(user_id, server_id)
    if runtime.get_cooldown(key) is not None:
        return
    runtime.begin_cooldown(key).expires_at = utc_now() + _REMINDER_INTERVAL
    await emit_notification_safely(
        app,
        payload,
        user_id=user_id,
        server_id=server_id,
        source_key=key[1],
        session=session,
    )


def forget_login_locked(app: Any, user_id: int, server_id: int) -> None:
    """锁定解除后调用，使账号再次被锁定时能立即提醒。"""
    NotificationService(app).runtime.discard_cooldown(_reminder_key(user_id, server_id))

"""开放注册与积分折扣到点启停的定时任务，以及启动时的恢复。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.time_utils import utc_now
from jobs.session import job_session
from models.orm import MEDIA_SERVER_TYPES, RegistrationMode
from repositories.config_repo import ConfigRepository
from repositories.server_repo import ServerRepository
from services.points_discount_announcement_service import (
    handle_points_discount_expired,
    sync_points_discount_announcement,
)
from services.registration_announcement_service import (
    close_expired_timed_registration,
    parse_registration_deadline,
    sync_registration_announcement,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

from core.app_context import find_current_app


async def run_registration_close(server_id: int) -> None:
    """单次事件调度入口：限时开放注册到达截止时间后自动关闭并取消主群置顶公告。

    Args:
        server_id: 目标媒体服务器 ID。
    """

    app = find_current_app()
    if app is None:
        return
    async with job_session(f"关闭服务器 {server_id} 的限时开放注册") as session:
        await close_expired_timed_registration(app, session, int(server_id))


async def recover_registration_announcements_and_schedules(app: FastAPI) -> None:
    """应用启动时恢复限时开放注册关闭任务，并校准停机期间已截止/名额已满的置顶公告。"""

    async with job_session("恢复开放注册公告与定时关闭") as session:
        repo = ServerRepository(session)
        servers = await repo.get_all()
        now = utc_now()
        for server in servers:
            if server.server_type not in MEDIA_SERVER_TYPES:
                continue
            if server.registration_mode == RegistrationMode.TIME:
                deadline = parse_registration_deadline(server.registration_time_limit)
                if deadline is None or deadline <= now:
                    await close_expired_timed_registration(app, session, server.id)
                else:
                    await sync_registration_announcement(app, session, server.id)
            elif (
                server.registration_mode == RegistrationMode.COUNT
                and int(server.registration_count_limit or 0) <= 0
            ):
                await repo.update(server.id, registration_mode=RegistrationMode.DEFAULT)
                await sync_registration_announcement(
                    app,
                    session,
                    server.id,
                    close_reason="count_exhausted",
                )
            elif server.registration_pin_chat_id and server.registration_pin_message_id:
                # 校准停机前未及时清理的残留置顶公告或恢复中的公告状态
                await sync_registration_announcement(app, session, server.id)


async def run_points_discount_start() -> None:
    """单次事件调度入口：积分限时折扣到达开始时间后同步发布主群置顶公告。"""

    app = find_current_app()
    if app is None:
        return
    async with job_session("发布积分折扣公告") as session:
        await sync_points_discount_announcement(app, session)


async def run_points_discount_end() -> None:
    """单次事件调度入口：积分限时折扣到达截止时间后自动关闭并取消主群置顶公告。"""

    app = find_current_app()
    if app is None:
        return
    async with job_session("结束积分折扣") as session:
        await handle_points_discount_expired(app, session)


async def recover_points_discount_announcement_and_schedules(app: FastAPI) -> None:
    """应用启动时恢复积分限时折扣定时启停任务并校准停机期间到期的置顶公告。"""

    async with job_session("恢复积分折扣公告与定时任务") as session:
        config_repo = ConfigRepository(session)
        snapshot = config_repo.get_points_discount_snapshot()
        (
            pin_chat_id,
            pin_msg_id,
        ) = config_repo.get_points_discount_pin_message()
        if snapshot.active or snapshot.scheduled:
            await sync_points_discount_announcement(app, session)
        elif snapshot.enabled or (pin_chat_id and pin_msg_id):
            await handle_points_discount_expired(app, session)

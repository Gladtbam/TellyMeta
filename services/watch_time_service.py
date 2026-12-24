"""媒体播放时长去重状态机与 Emby 按需主动会话心跳服务"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from fastapi import FastAPI

from services.watch_time.heartbeat import (
    clear_all_emby_heartbeat_jobs,
    remove_emby_heartbeat_job,
)
from services.watch_time.playback import PlaybackEvents
from services.watch_time.reconcile import SessionReconciler


class WatchTimeService(PlaybackEvents, SessionReconciler):
    """播放时长状态机与 Emby 心跳对账服务"""


async def stop_watch_time_tracking(
    app: FastAPI, session: AsyncSession, server_id: int | None = None
) -> None:
    """停用活跃播放会话并移除 Emby 心跳任务（保留历史记录）。

    Args:
        app: FastAPI 应用实例，用于访问调度器。
        session: 异步数据库会话。
        server_id: 目标服务器 ID；传入 ``None`` 时作用于全部服务器。
    """
    await WatchTimeService(session).deactivate_server_sessions(server_id, commit=True)
    scheduler = getattr(app.state, "scheduler", None)
    if server_id is None:
        clear_all_emby_heartbeat_jobs(scheduler)
    else:
        remove_emby_heartbeat_job(scheduler, server_id)

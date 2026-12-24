"""Emby 播放会话的定时核对与启动恢复。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from loguru import logger

from core.database import async_session
from repositories.config_repo import ConfigRepository

if TYPE_CHECKING:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from fastapi import FastAPI

    from clients.media_service import MediaService
from repositories.watch_time_repo import WatchTimeRepository
from services.watch_time.heartbeat import (
    clear_all_emby_heartbeat_jobs,
    ensure_emby_heartbeat_job,
    get_server_heartbeat_lock,
)
from services.watch_time_service import WatchTimeService


async def run_emby_heartbeat_tick(app: FastAPI, server_id: int) -> None:
    """Emby 单例心跳定时器回调函数，在独立数据库会话中完成一次全量对账

    Args:
        app: FastAPI 应用实例，用于读取 ``media_clients`` 与 ``scheduler``。
        server_id: 目标 Emby 服务器 ID。
    """

    async with async_session() as session:
        try:
            service = WatchTimeService(session, app=app)
            media_clients: dict[int, MediaService] = getattr(
                app.state, "media_clients", {}
            )
            scheduler: AsyncIOScheduler | None = getattr(app.state, "scheduler", None)
            await service.reconcile_emby_server_heartbeat(
                server_id,
                media_client=media_clients.get(server_id),
                scheduler=scheduler,
                app=app,
                commit=True,
            )
            await session.commit()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("Emby 服务器 {} 心跳对账失败: {}", server_id, exc)
            await session.rollback()
        finally:
            await session.close()


async def recover_active_emby_heartbeats(app: FastAPI) -> None:
    """应用启动时清理孤儿活跃会话，并恢复符合条件的 Emby 服务器按需心跳

    副作用：
    - 若全局播放时长已关闭，清理遗留的全部活跃会话并清空心跳任务（不改动历史统计）；
    - 否则先停用已禁用、关闭统计或非 Emby 服务器的遗留活跃会话，再为仍有在播会话的 Emby 服务器重新挂载心跳；
    - 结束前提交数据库会话以持久化启动清理结果。

    Args:
        app: FastAPI 应用实例。
    """

    async with async_session() as session:
        try:
            cfg = ConfigRepository(session)
            service = WatchTimeService(session)
            scheduler: AsyncIOScheduler | None = getattr(app.state, "scheduler", None)
            if not await cfg.is_watch_time_enabled():
                await service.deactivate_server_sessions(None, commit=True)
                clear_all_emby_heartbeat_jobs(scheduler)
                return

            repo = WatchTimeRepository(session)
            orphan_server_ids = await repo.list_unheartbeatable_server_ids()
            for orphan_server_id in orphan_server_ids:
                await service.deactivate_server_sessions(orphan_server_id, commit=True)

            wt_cfg = await cfg.get_watch_time_config()
            servers = await repo.list_heartbeat_servers()
            await session.commit()

            for srv in servers:
                async with get_server_heartbeat_lock(srv.id):
                    ensure_emby_heartbeat_job(
                        scheduler,
                        app,
                        srv.id,
                        wt_cfg["watch_time_heartbeat_interval_seconds"],
                    )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("启动恢复 Emby 播放心跳失败: {}", exc)
            await session.rollback()
        finally:
            await session.close()

"""Emby 会话心跳任务的登记与移除。"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from fastapi import FastAPI


EMBY_HEARTBEAT_JOB_PREFIX = "emby_watch_heartbeat_"

# 进程内服务器心跳互斥锁表：加锁顺序必须严格遵守 get_account_lock -> _SERVER_HEARTBEAT_LOCKS，严禁逆序嵌套
_SERVER_HEARTBEAT_LOCKS: dict[int, asyncio.Lock] = {}


def emby_heartbeat_job_id(server_id: int) -> str:
    """生成指定 Emby 服务器单例心跳任务的调度器 ID

    Args:
        server_id: Emby 服务器实例 ID。

    Returns:
        形如 ``emby_watch_heartbeat_{server_id}`` 的唯一任务 ID。
    """
    return f"{EMBY_HEARTBEAT_JOB_PREFIX}{server_id}"


def get_server_heartbeat_lock(server_id: int) -> asyncio.Lock:
    """获取指定服务器心跳任务启停同步锁

    Note:
        调用方若同时需要账号锁与心跳锁，必须先获取账号锁再获取心跳锁。

    Args:
        server_id: 媒体服务器实例 ID。

    Returns:
        对应服务器维度的 ``asyncio.Lock``。
    """
    lock = _SERVER_HEARTBEAT_LOCKS.get(server_id)
    if lock is None:
        lock = asyncio.Lock()
        _SERVER_HEARTBEAT_LOCKS[server_id] = lock
    return lock


def _emby_heartbeat_jobstore(scheduler: Any) -> str:
    """返回心跳任务所在的 JobStore；显式指定可避免逐事件对持久化 JobStore 同步查库。"""
    return "memory" if "memory" in getattr(scheduler, "_jobstores", {}) else "default"


def ensure_emby_heartbeat_job(
    scheduler: AsyncIOScheduler | None,
    app: FastAPI,
    server_id: int,
    interval_seconds: int,
) -> None:
    """为指定 Emby 服务器注册内存 JobStore 的按需单例会话心跳任务

    Args:
        scheduler: 应用持有的 ``AsyncIOScheduler``；为 ``None`` 时跳过。
        app: FastAPI 应用实例，用于心跳回调访问数据库与媒体客户端。
        server_id: 目标 Emby 服务器 ID。
        interval_seconds: 心跳轮询间隔秒数（最小限制为 5 秒）。
    """
    if scheduler is None:
        return
    job_id = emby_heartbeat_job_id(server_id)
    jobstore = _emby_heartbeat_jobstore(scheduler)
    if scheduler.get_job(job_id, jobstore=jobstore) is not None:
        return

    scheduler.add_job(
        "jobs.watch_time:run_emby_heartbeat_tick",
        "interval",
        seconds=max(5, interval_seconds),
        args=[app, server_id],
        id=job_id,
        jobstore=jobstore,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )


def remove_emby_heartbeat_job(
    scheduler: AsyncIOScheduler | None,
    server_id: int,
) -> None:
    """当 Emby 服务器关闭采集或活跃播放归零时，移除其单例心跳任务

    Args:
        scheduler: 应用调度器实例；为 ``None`` 时直接跳过。
        server_id: 目标 Emby 服务器 ID。
    """
    if scheduler is None:
        return
    job_id = emby_heartbeat_job_id(server_id)
    jobstore = _emby_heartbeat_jobstore(scheduler)
    if scheduler.get_job(job_id, jobstore=jobstore) is None:
        return
    with contextlib.suppress(Exception):
        scheduler.remove_job(job_id, jobstore=jobstore)


def clear_all_emby_heartbeat_jobs(scheduler: AsyncIOScheduler | None) -> int:
    """移除调度器中全部按服务器注册的 Emby 播放心跳任务

    Args:
        scheduler: 应用调度器实例；为 ``None`` 时返回 ``0``。

    Returns:
        成功尝试移除的 Emby 心跳任务数量。
    """
    if scheduler is None:
        return 0
    removed = 0
    for job in list(scheduler.get_jobs()):
        job_id = getattr(job, "id", "")
        if isinstance(job_id, str) and job_id.startswith(EMBY_HEARTBEAT_JOB_PREFIX):
            with contextlib.suppress(Exception):
                scheduler.remove_job(job_id)
                removed += 1
    return removed


def reschedule_emby_heartbeat_jobs(
    scheduler: AsyncIOScheduler | None, interval_seconds: int
) -> int:
    """热更新调度器中所有运行中 Emby 心跳任务的触发周期

    Args:
        scheduler: 应用调度器实例；为 ``None`` 时返回 ``0``。
        interval_seconds: 新的轮询间隔秒数（低于 5 秒自动兜底为 5 秒）。

    Returns:
        成功重调度的 Emby 心跳任务数量。
    """
    if scheduler is None:
        return 0
    safe_seconds = max(5, interval_seconds)
    updated = 0
    for job in list(scheduler.get_jobs()):
        job_id = getattr(job, "id", "")
        if isinstance(job_id, str) and job_id.startswith(EMBY_HEARTBEAT_JOB_PREFIX):
            with contextlib.suppress(Exception):
                scheduler.reschedule_job(
                    job_id,
                    trigger="interval",
                    seconds=safe_seconds,
                )
                updated += 1
    return updated

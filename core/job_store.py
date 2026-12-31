"""APScheduler 调度器与持久化 JobStore 的构造。"""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from loguru import logger
from sqlalchemy.engine import make_url

from core.database import get_sync_database_url
from core.time_utils import get_configured_timezone

_JOBS_TABLE = "apscheduler_jobs"


class ResilientAsyncIOScheduler(AsyncIOScheduler):
    """JobStore 临时不可用时仍会继续调度的 ``AsyncIOScheduler``。

    上游实现中，若任务提交后更新或删除 JobStore 记录失败，异常会穿透唤醒回调且不再设置
    下一次唤醒，此后全部定时任务停摆，直到有新任务登记。
    """

    def _process_jobs(self) -> float | None:
        try:
            return super()._process_jobs()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("处理定时任务时 JobStore 异常，稍后重试: {}", exc)
            return self.jobstore_retry_interval


def sqlite_job_store_path(app_db: Path) -> Path:
    """返回 SQLite 业务库对应的独立定时任务库文件路径。"""
    return app_db.with_name(f"{app_db.stem}-jobs{app_db.suffix or '.db'}")


def _sqlite_file(sync_url: str) -> Path | None:
    """返回 SQLite 连接串对应的本地文件；内存库、URI 形式或其它数据库返回 ``None``。"""
    url = make_url(sync_url)
    if url.get_backend_name() != "sqlite" or not url.database:
        return None
    if url.database.startswith((":memory:", "file:")):
        return None
    return Path(url.database)


def _copy_existing_jobs(source: Path, target: Path) -> None:
    """首次启用独立任务库时，从业务库复制已有的持久化任务。"""
    partial = target.with_name(f"{target.name}.partial")
    partial.unlink(missing_ok=True)
    with closing(sqlite3.connect(partial)) as conn:
        conn.execute("ATTACH DATABASE ? AS app", (str(source),))
        ddl = conn.execute(
            "SELECT sql FROM app.sqlite_master WHERE tbl_name = ? AND sql IS NOT NULL"
            " ORDER BY type = 'table' DESC",
            (_JOBS_TABLE,),
        ).fetchall()
        for (statement,) in ddl:
            conn.execute(statement)
        if ddl:
            conn.execute(
                f"INSERT INTO main.{_JOBS_TABLE} SELECT * FROM app.{_JOBS_TABLE}"
            )
        conn.commit()
    partial.replace(target)


def resolve_job_store_url(database_url: str) -> str:
    """返回持久化 JobStore 的同步连接串。

    JobStore 在事件循环线程内同步读写。SQLite 只允许单个写者，若与业务库共用文件，
    某个会话持有未提交写入时 JobStore 会一直阻塞事件循环直到锁等待超时，而该会话恰好也因此
    无法提交。故 SQLite 使用同目录下的独立文件；PostgreSQL 仍与业务库共用。
    """
    sync_url = get_sync_database_url(database_url)
    app_db = _sqlite_file(sync_url)
    if app_db is None:
        return sync_url

    jobs_db = sqlite_job_store_path(app_db)
    if app_db.exists() and not jobs_db.exists():
        try:
            _copy_existing_jobs(app_db, jobs_db)
        except (sqlite3.Error, OSError) as exc:
            # 账号、公告类任务会在启动校准时重新登记，复制失败不阻断启动
            logger.exception("复制既有定时任务到独立任务库失败: {}", exc)
    return (
        make_url(sync_url)
        .set(database=str(jobs_db))
        .render_as_string(hide_password=False)
    )


def schedule_once(
    app: Any, job_id: str, func: str, run_date: datetime, *args: Any
) -> None:
    """登记只保存在内存中的单次任务，取代同名任务；重启后由各功能的启动恢复重新登记。

    Args:
        app: 应用实例，作为任务的第一个参数。
        job_id: 任务 ID。
        func: 任务函数的位置，例如 ``jobs.games:run_game_round_timeout``。
        run_date: 执行时间；已经过去时立即执行。
        args: 传给任务的其余参数。
    """
    app.state.scheduler.add_job(
        func,
        "date",
        run_date=run_date,
        args=[app, *args],
        id=job_id,
        replace_existing=True,
        jobstore="memory",
        misfire_grace_time=None,
    )


def create_scheduler(database_url: str) -> AsyncIOScheduler:
    """创建应用调度器：``default`` 为持久化 JobStore，``memory`` 仅存活于当前进程。"""
    return ResilientAsyncIOScheduler(
        jobstores={
            "default": SQLAlchemyJobStore(url=resolve_job_store_url(database_url)),
            # Emby 播放态按需心跳仅作用于运行期进程，使用内存 JobStore 避免重启残留无效持久化任务
            "memory": MemoryJobStore(),
        },
        timezone=get_configured_timezone(),
        # 默认只容忍 1 秒延迟，事件循环短暂繁忙就会跳过当天的封禁、结算或备份
        job_defaults={"misfire_grace_time": 3600, "coalesce": True},
    )

"""数据库备份：生成可独立使用的 SQLite 文件，并可额外复制到其他磁盘。

无论使用哪种数据库，备份都是同样表结构的 SQLite 文件：SQLite 直接作为数据库文件恢复，
PostgreSQL 用 ``scripts.migrate_db`` 导回，不依赖 ``pg_dump`` 与服务器版本。
"""

from __future__ import annotations

import asyncio
import re
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from loguru import logger
from sqlalchemy import NullPool, make_url, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

import models.orm  # noqa: F401  # 登记全部业务表
from core.config import get_settings
from core.database import DATA_DIR, DATABASE_URL, IS_SQLITE, Base, async_engine
from core.job_store import sqlite_job_store_path
from core.table_copy import copy_all_tables
from core.time_utils import local_now
from repositories.config_repo import ConfigRepository

BACKUP_DIR = DATA_DIR / "backups"
# 只清理由本程序生成的文件；``.partial`` 是进程被强制结束时留下的半成品
_BACKUP_NAME = re.compile(
    r"tellymeta_\d{8}(_\d{6})?(-jobs)?\.db(\.partial(-journal)?)?"
)


class BackupError(Exception):
    """备份未完成，异常信息可直接展示给管理员。"""


def _copy_sqlite(source: Path, target: Path) -> None:
    """在线复制 SQLite 数据库，期间不影响正常读写。"""
    # 只读打开：路径有误时直接报错，而不是新建空库并把空备份当作成功
    with (
        closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(target)) as dst,
    ):
        src.backup(dst)


def _check_sqlite(path: Path) -> None:
    """确认备份可以正常读取，避免用损坏的数据替换之前完好的备份。"""
    with closing(sqlite3.connect(path)) as connection:
        (result,) = connection.execute("PRAGMA quick_check(1)").fetchone()
    if result != "ok":
        raise BackupError(f"数据库文件已损坏: {result}")


async def _export_postgres(target: Path) -> None:
    """把 PostgreSQL 某一时刻的全部业务数据导出为 SQLite 文件。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{target}", poolclass=NullPool)
    try:
        async with async_engine.connect() as source, engine.begin() as destination:
            # 整个导出过程使用同一个快照，各表数据互相一致
            await source.execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            )
            await destination.run_sync(Base.metadata.create_all)
            counts = await copy_all_tables(source, destination)
            version = await source.scalar(
                text("SELECT version_num FROM alembic_version")
            )
            await destination.execute(
                text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            )
            await destination.execute(
                text("INSERT INTO alembic_version VALUES (:version)"),
                {"version": version},
            )
    finally:
        await engine.dispose()
    logger.debug("PostgreSQL 导出完成: {} 行", sum(counts.values()))


def _sqlite_database_path() -> Path:
    database = make_url(DATABASE_URL).database
    if not database or database.startswith((":memory:", "file:")):
        raise BackupError("SQLite 内存库无法备份")
    return Path(database).resolve()


def _remove_partial(partial: Path) -> None:
    for path in (partial, partial.with_name(f"{partial.name}-journal")):
        path.unlink(missing_ok=True)


async def _create_backup(target: Path) -> list[Path]:
    """生成并校验备份，全部完成后才替换同名文件；返回生成的文件。"""
    jobs_target = sqlite_job_store_path(target)
    partials = {p: p.with_name(f"{p.name}.partial") for p in (target, jobs_target)}
    for partial in partials.values():
        _remove_partial(partial)
    try:
        if IS_SQLITE:
            database = _sqlite_database_path()
            await asyncio.to_thread(_copy_sqlite, database, partials[target])
            jobs = sqlite_job_store_path(database)
            if jobs.exists():
                await asyncio.to_thread(_copy_sqlite, jobs, partials[jobs_target])
        else:
            await _export_postgres(partials[target])
        files = {p: partial for p, partial in partials.items() if partial.exists()}
        for partial in files.values():
            await asyncio.to_thread(_check_sqlite, partial)
        for final, partial in files.items():
            partial.replace(final)
        return list(files)
    finally:
        # 失败时立即删除半成品：磁盘写满时，正在使用的数据库需要这些空间
        for partial in partials.values():
            _remove_partial(partial)


def get_copy_dir() -> Path | None:
    """返回额外保存备份的目录；未设置时返回 ``None``。"""
    configured = get_settings().backup_copy_dir.strip()
    return Path(configured).expanduser() if configured else None


def _is_on_data_disk(directory: Path) -> bool:
    return directory.stat().st_dev == DATA_DIR.stat().st_dev


def _require_other_disk(directory: Path) -> None:
    """确认额外目录可用；磁盘未挂载时，目录可能不存在，也可能只是原磁盘上的空挂载点。"""
    if not directory.is_dir():
        raise BackupError(f"目录不存在，可能是磁盘未挂载: {directory}")
    if _is_on_data_disk(directory):
        raise BackupError(
            f"目录与数据目录在同一块磁盘上，可能是磁盘未挂载: {directory}"
        )


def check_copy_dir() -> None:
    """启动时检查额外备份目录，有问题只记录日志。"""
    directory = get_copy_dir()
    if directory is None:
        return
    try:
        _require_other_disk(directory)
    except (BackupError, OSError) as exc:
        logger.error("额外备份目录不可用: {}", exc)
    else:
        logger.info("数据库备份会同时复制到 {}", directory)


def _copy_files(files: list[Path], directory: Path) -> None:
    _require_other_disk(directory)
    for file in files:
        partial = directory / f"{file.name}.partial"
        try:
            shutil.copyfile(file, partial)
            partial.replace(directory / file.name)
        finally:
            partial.unlink(missing_ok=True)


def _remove_expired(directory: Path, retention_days: int) -> None:
    """删除超过保留天数的备份；``retention_days`` 不大于 0 时不清理。"""
    if retention_days <= 0:
        return
    expired_before = time.time() - 86400 * retention_days
    for file in directory.iterdir():
        try:
            if (
                _BACKUP_NAME.fullmatch(file.name)
                and file.stat().st_mtime < expired_before
            ):
                file.unlink()
                logger.info("删除过期备份文件: {}", file)
        except OSError as exc:
            logger.warning("删除过期备份文件失败: {}", exc)


async def backup_database(*, manual: bool = False) -> Path:
    """备份数据库并按设置复制到额外目录，返回数据目录中的备份文件。

    Args:
        manual: 手动备份的文件名带时间，不会覆盖每日备份，也不清理旧备份。

    Raises:
        BackupError: 备份或复制失败。备份失败时不清理旧备份；仅复制失败时只清理数据目录。
    """
    stamp = local_now().strftime("%Y%m%d_%H%M%S" if manual else "%Y%m%d")
    target = BACKUP_DIR / f"tellymeta_{stamp}.db"
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        files = await _create_backup(target)
    except (sqlite3.Error, SQLAlchemyError, OSError) as exc:
        raise BackupError(str(exc) or type(exc).__name__) from exc
    logger.info("数据库备份成功: {}", target)

    days = ConfigRepository.get_ops_config_from_cache()["db_backup_retention_days"]
    if not manual:
        # 先于复制执行：额外目录长期不可用时，旧备份不能在数据库所在磁盘上越积越多
        await asyncio.to_thread(_remove_expired, BACKUP_DIR, days)

    copy_dir = get_copy_dir()
    if copy_dir is not None:
        try:
            await asyncio.to_thread(_copy_files, files, copy_dir)
        except (BackupError, OSError) as exc:
            raise BackupError(
                f"备份已保存到 {target}，但复制到额外目录失败: {exc}"
            ) from exc
        logger.info("数据库备份已复制到 {}", copy_dir)
        if not manual:
            await asyncio.to_thread(_remove_expired, copy_dir, days)
    return target

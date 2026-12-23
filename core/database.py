import sqlite3
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from loguru import logger
from sqlalchemy import MetaData, event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from core.config import get_data_dir, get_settings
from core.time_utils import local_now, utc_now

DATA_DIR = get_data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)


def normalize_async_database_url(raw_url: str | None) -> str:
    """规范化异步数据库连接字符串，未配置时默认回退到本地 SQLite"""
    url = (raw_url or "").strip()
    if not url:
        return f"sqlite+aiosqlite:///{DATA_DIR / 'tellymeta.db'}"
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url[len("postgresql://") :]
    if url.startswith("postgresql+psycopg://"):
        return "postgresql+asyncpg://" + url[len("postgresql+psycopg://") :]
    if url.startswith("postgresql+psycopg2://"):
        return "postgresql+asyncpg://" + url[len("postgresql+psycopg2://") :]
    if url.startswith("sqlite://") and not url.startswith("sqlite+aiosqlite://"):
        return "sqlite+aiosqlite://" + url[len("sqlite://") :]
    return url


def is_sqlite_url(url: str) -> bool:
    """判断连接字符串是否为 SQLite"""
    return url.lower().startswith("sqlite")


def get_sync_database_url(url: str) -> str:
    """将异步连接字符串转换为 APScheduler 等组件所需的同步 SQLAlchemy URL"""
    if url.startswith("sqlite+aiosqlite://"):
        return "sqlite://" + url[len("sqlite+aiosqlite://") :]
    if url.startswith("postgresql+asyncpg://"):
        return "postgresql+psycopg://" + url[len("postgresql+asyncpg://") :]
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


DATABASE_URL = normalize_async_database_url(get_settings().database_url)
IS_SQLITE = is_sqlite_url(DATABASE_URL)

_ENGINE_CONNECT_ARGS: dict[str, object] = (
    {"server_settings": {"timezone": "UTC"}}
    if DATABASE_URL.startswith("postgresql+asyncpg://")
    else {}
)

async_engine = create_async_engine(
    url=DATABASE_URL,
    echo=False,
    future=True,
    pool_size=20,
    max_overflow=40,
    hide_parameters=True,  # 异常文本不携带 SQL 绑定值，避免凭据写入日志
    connect_args=_ENGINE_CONNECT_ARGS,
)

async_session: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=async_engine, class_=AsyncSession, expire_on_commit=False
)

if IS_SQLITE:

    @event.listens_for(async_engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.close()


naming_convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Sqlalchemy模型的基类。"""

    metadata = MetaData(naming_convention=naming_convention)

    def __repr__(self) -> str:
        """返回模型的列名和对应的值。"""
        return f"{self.__class__.__name__}({', '.join(f'{col.name}={getattr(self, col.name)}' for col in self.__table__.columns)})"


async def get_db() -> AsyncGenerator[AsyncSession]:
    """提供异步数据库会话的生成器。
    用于依赖注入，确保每次请求都能获取到一个新的会话，并在请求结束时关闭会话。
    Yields:
        AsyncSession: 异步数据库会话对象。
    Raises:
        Exception: 如果会话操作失败，将回滚事务并抛出异常。
    """
    async with async_session() as session:
        try:
            yield session
        except HTTPException, RequestValidationError:
            await session.rollback()
            raise
        except Exception as e:  # pylint: disable=broad-exception-caught
            await session.rollback()
            logger.exception("数据库会话错误：{}", e)
            raise
        finally:
            await session.close()  # 关闭会话


@dataclass(frozen=True, slots=True)
class DatabaseBackupResult:
    """SQLite 数据库备份执行结果，用于区分跳过、成功与真实失败。"""

    status: Literal["ok", "skipped", "failed"]
    backup_path: str = ""
    error_message: str = ""

    @property
    def ok(self) -> bool:
        """非失败（包括非 SQLite 跳过与备份成功）返回 True。"""
        return self.status != "failed"


def _sqlite_database_path(database_url: str) -> Path:
    """返回 SQLite 连接串对应的数据库文件绝对路径。

    Raises:
        ValueError: 使用内存库，没有可备份的文件。
    """
    database = make_url(database_url).database
    if not database or database.startswith((":memory:", "file:")):
        raise ValueError("SQLite 内存库无法备份")
    return Path(database).resolve()


def sqlite_job_store_path(app_db: Path) -> Path:
    """返回 SQLite 业务库对应的独立定时任务库文件路径。"""
    return app_db.with_name(f"{app_db.stem}-jobs{app_db.suffix or '.db'}")


async def _backup_sqlite_file(source: Path, target: Path) -> None:
    """在线备份单个 SQLite 文件。"""
    import aiosqlite

    async with (
        # 只读打开：路径有误时直接报错，而不是新建空库并把空备份当作成功
        aiosqlite.connect(f"{source.as_uri()}?mode=ro", uri=True) as src_db,
        aiosqlite.connect(target) as dst_db,
    ):
        await src_db.backup(dst_db)


async def backup_database() -> DatabaseBackupResult:
    """备份业务库与定时任务库（仅 SQLite 模式执行本地文件备份）。

    Returns:
        ``DatabaseBackupResult`` 对象，显式区分非 SQLite 跳过、成功与真实失败。
    """
    if not IS_SQLITE:
        logger.debug("当前使用非 SQLite 数据库，跳过本地文件备份")
        return DatabaseBackupResult(status="skipped")

    backup_dir = DATA_DIR / "backups"
    backup_file = backup_dir / f"tellymeta_{local_now().strftime('%Y%m%d')}.db"

    try:
        db_path = _sqlite_database_path(DATABASE_URL)
        backup_dir.mkdir(parents=True, exist_ok=True)
        await _backup_sqlite_file(db_path, backup_file)
        jobs_db = sqlite_job_store_path(db_path)
        if jobs_db.exists():
            await _backup_sqlite_file(jobs_db, sqlite_job_store_path(backup_file))
        logger.info("数据库备份成功: {}", backup_file.name)
    except (sqlite3.Error, OSError, ValueError) as e:
        logger.exception("备份数据库时出错: {}", e)
        return DatabaseBackupResult(
            status="failed",
            backup_path=str(backup_file),
            error_message=str(e) or type(e).__name__,
        )

    from repositories.config_repo import ConfigRepository

    retention_days = ConfigRepository.get_ops_config_from_cache()[
        "db_backup_retention_days"
    ]
    if retention_days <= 0:
        return DatabaseBackupResult(status="ok", backup_path=str(backup_file))

    for file in backup_dir.iterdir():
        try:
            if (
                file.is_file()
                and file.name.endswith(".db")
                and file.stat().st_mtime
                < utc_now().timestamp() - 86400 * retention_days
            ):
                file.unlink()
                logger.info("删除过期备份文件: {}", file.name)
        except (FileNotFoundError, PermissionError, OSError) as e:
            logger.exception("删除过期备份文件时出错: {}", e)

    return DatabaseBackupResult(status="ok", backup_path=str(backup_file))

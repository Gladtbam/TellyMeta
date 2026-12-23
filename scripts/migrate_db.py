"""SQLite 与 PostgreSQL 双向数据迁移脚本。

用法示例:
    # 将默认 SQLite 迁移到 .env 中配置的 PostgreSQL
    uv run python -m scripts.migrate_db

    # 显式指定源库与目标库（支持 SQLite 文件路径或完整 URL）
    uv run python -m scripts.migrate_db \\
        --source /var/lib/tellymeta/tellymeta.db \\
        --target postgresql+asyncpg://user:pass@127.0.0.1:5432/tellymeta

    # 将每日备份恢复到 PostgreSQL，覆盖现有数据
    uv run python -m scripts.migrate_db \\
        --source /var/lib/tellymeta/backups/tellymeta_20261223.db --truncate

    # 清空目标库已有数据后重新迁移
    uv run python -m scripts.migrate_db --truncate
"""

import argparse
import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import BigInteger, Integer, literal_column, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from core.database import (
    DATA_DIR,
    DATABASE_URL,
    is_sqlite_url,
    normalize_async_database_url,
)
from core.table_copy import copy_all_tables
from models.orm import Base

ROOT_DIR = Path(__file__).resolve().parent.parent


def resolve_database_url(raw: str | None, default_url: str) -> str:
    """将命令行传入的文件路径或数据库 URL 解析为规范化的异步连接字符串"""
    value = (raw or "").strip()
    if not value:
        return default_url
    if "://" not in value:
        sqlite_path = Path(value).expanduser().resolve()
        return f"sqlite+aiosqlite:///{sqlite_path}"
    return normalize_async_database_url(value)


def mask_database_url(url: str) -> str:
    """隐藏数据库 URL 中的密码，避免日志或终端输出泄露敏感凭据"""
    try:
        return make_url(url).render_as_string(hide_password=True)
    except ArgumentError, ValueError:
        return url


def _alembic_config(url: str) -> Config:
    config = Config(str(ROOT_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    config.attributes["sqlalchemy.url"] = url
    return config


def upgrade_schema(url: str) -> None:
    """将数据库的表结构升级到当前程序的版本"""
    command.upgrade(_alembic_config(url), "head")


@contextmanager
def current_schema(source_url: str) -> Iterator[str]:
    """源库是旧版本的 SQLite（如升级前的备份）时，改用升级后的临时副本，不改动原文件"""
    database = make_url(source_url).database
    if not is_sqlite_url(source_url) or not database or not Path(database).is_file():
        yield source_url
        return
    head = ScriptDirectory.from_config(_alembic_config(source_url)).get_current_head()
    with closing(sqlite3.connect(database)) as source:
        row = source.execute("SELECT version_num FROM alembic_version").fetchone()
        if row and row[0] == head:
            yield source_url
            return
        print("源数据库是旧版本，正在升级临时副本（不改动原文件）...")
        with TemporaryDirectory(prefix="tellymeta-") as directory:
            copy = Path(directory) / "source.db"
            with closing(sqlite3.connect(copy)) as target:
                source.backup(target)
            copy_url = f"sqlite+aiosqlite:///{copy}"
            upgrade_schema(copy_url)
            yield copy_url


_ALEMBIC_SEEDED_TABLES = frozenset({"notification_routes"})


async def _reset_postgres_sequences(target_conn: Any) -> None:
    """重置 PostgreSQL 自增主键序列，防止迁移后新插入记录发生主键冲突"""
    for table in Base.metadata.sorted_tables:
        for col in table.columns:
            if (
                col.primary_key
                and isinstance(col.type, (Integer, BigInteger))
                and col.autoincrement is not False
            ):
                seq_name = await target_conn.scalar(
                    text("SELECT pg_get_serial_sequence(:table_name, :col_name)"),
                    {"table_name": table.name, "col_name": col.name},
                )
                if not seq_name:
                    continue
                quoted_table = f'"{table.name.replace(chr(34), chr(34) * 2)}"'
                quoted_col = f'"{col.name.replace(chr(34), chr(34) * 2)}"'
                await target_conn.execute(
                    text(
                        f"SELECT setval(:seq_name, COALESCE((SELECT MAX({quoted_col}) FROM {quoted_table}), 1), "
                        f"(SELECT MAX({quoted_col}) IS NOT NULL FROM {quoted_table}))"
                    ),
                    {"seq_name": seq_name},
                )


async def migrate_database(
    source_url: str,
    target_url: str,
    *,
    truncate: bool = False,
    dry_run: bool = False,
) -> dict[str, int]:
    """将源库全部 ORM 表数据按外键拓扑顺序迁移至目标库，返回各表迁移行数"""
    if source_url == target_url:
        raise ValueError("源数据库与目标数据库不能相同")

    source_engine = create_async_engine(source_url, pool_pre_ping=True)
    target_engine = create_async_engine(target_url, pool_pre_ping=True)
    tables = list(Base.metadata.sorted_tables)
    counts: dict[str, int] = {}

    try:
        async with source_engine.connect() as src_conn:
            for table in tables:
                row_count = await src_conn.scalar(
                    select(literal_column("COUNT(*)")).select_from(table)
                )
                counts[table.name] = int(row_count or 0)

            if dry_run:
                return counts

            async with target_engine.begin() as dst_conn:
                # 先检查目标库是否已有数据
                non_empty_tables: dict[str, int] = {}
                for table in tables:
                    dst_count = int(
                        await dst_conn.scalar(
                            select(literal_column("COUNT(*)")).select_from(table)
                        )
                        or 0
                    )
                    if dst_count > 0:
                        non_empty_tables[table.name] = dst_count

                # 全新目标库仅含 Alembic 写入的种子数据，以源库数据替换即可
                only_seeded = non_empty_tables.keys() <= _ALEMBIC_SEEDED_TABLES
                if not only_seeded and not truncate:
                    raise RuntimeError(
                        "目标数据库以下表已存在数据: "
                        + ", ".join(f"{k}({v})" for k, v in non_empty_tables.items())
                        + "。如需覆盖请添加 --truncate 参数。"
                    )

                if non_empty_tables:
                    for table in reversed(tables):
                        await dst_conn.execute(table.delete())

                counts = await copy_all_tables(src_conn, dst_conn)

                if not is_sqlite_url(target_url):
                    await _reset_postgres_sequences(dst_conn)

        return counts
    finally:
        await source_engine.dispose()
        await target_engine.dispose()


def main() -> None:
    """命令行入口"""
    default_sqlite_url = f"sqlite+aiosqlite:///{DATA_DIR / 'tellymeta.db'}"
    parser = argparse.ArgumentParser(
        description="TellyMeta SQLite 与 PostgreSQL 双向数据迁移工具"
    )
    parser.add_argument(
        "--source",
        default=None,
        help="源数据库 URL 或 SQLite 文件路径（默认使用系统标准数据目录下的 tellymeta.db）",
    )
    parser.add_argument(
        "--target",
        default=None,
        help="目标数据库 URL 或 SQLite 文件路径（默认读取 .env 中的 database_url）",
    )
    parser.add_argument(
        "--truncate",
        action="store_true",
        help="迁移前清空目标库现有数据",
    )
    parser.add_argument(
        "--skip-alembic",
        action="store_true",
        help="跳过在目标库上执行 alembic upgrade head",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅统计源库各表记录数，不执行实际写入",
    )
    args = parser.parse_args()

    source_url = resolve_database_url(args.source, default_sqlite_url)
    target_url = resolve_database_url(args.target, DATABASE_URL)

    print(f"源数据库: {mask_database_url(source_url)}")
    print(f"目标数据库: {mask_database_url(target_url)}")

    if not args.dry_run and not args.skip_alembic:
        print("正在目标数据库执行 Alembic 表结构迁移...")
        upgrade_schema(target_url)

    with current_schema(source_url) as readable_url:
        counts = asyncio.run(
            migrate_database(
                readable_url,
                target_url,
                truncate=args.truncate,
                dry_run=args.dry_run,
            )
        )

    mode_label = "预演统计" if args.dry_run else "迁移完成"
    print(f"=== {mode_label} ===")
    for table_name, count in counts.items():
        print(f"  {table_name}: {count} 条")


if __name__ == "__main__":
    main()

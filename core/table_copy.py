"""在两个数据库之间复制全部业务表，供数据库迁移与备份使用。

使用同步驱动：SQLite 由 Python 自带的 ``sqlite3`` 读写，只安装 PostgreSQL 驱动时也能
生成与恢复备份。在事件循环中需要放到线程里执行。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import (
    Connection,
    Engine,
    NullPool,
    Table,
    bindparam,
    create_engine,
    select,
)

from core.database import Base, get_sync_database_url

_BATCH_ROWS = 500


def open_engine(url: str) -> Engine:
    """用同步驱动打开数据库；连接用完即关闭，不需要另外释放。"""
    return create_engine(
        get_sync_database_url(url),
        poolclass=NullPool,
        hide_parameters=True,  # 异常文本不携带 SQL 绑定值，避免凭据写入日志
    )


def _self_references(table: Table) -> list[str]:
    """返回指向同一张表的可空外键列（如 ``server_instances.qb_server_id``）。"""
    return [
        key.parent.name
        for key in table.foreign_keys
        if key.column.table is table and key.parent.nullable
    ]


def _copy_table(source: Connection, target: Connection, table: Table) -> int:
    """分批复制单张表，返回行数。"""
    self_references = _self_references(table)
    primary_key = [column.name for column in table.primary_key.columns]
    # 被引用的行可能排在后面，先留空插入，全部插入后再回填
    postponed: list[dict[str, Any]] = []
    count = 0

    result = source.execute(select(table).execution_options(yield_per=_BATCH_ROWS))
    for batch in result.mappings().partitions():
        rows = [dict(row) for row in batch]
        for row in rows:
            if any(row[name] is not None for name in self_references):
                postponed.append(
                    {f"_{name}": row[name] for name in primary_key + self_references}
                )
                row.update(dict.fromkeys(self_references))
        target.execute(table.insert(), rows)
        count += len(rows)

    if postponed:
        target.execute(
            table.update()
            .where(*(table.c[name] == bindparam(f"_{name}") for name in primary_key))
            .values({name: bindparam(f"_{name}") for name in self_references}),
            postponed,
        )
    return count


def copy_all_tables(source: Connection, target: Connection) -> dict[str, int]:
    """按外键依赖顺序复制全部业务表，返回各表行数。目标表必须为空。"""
    tables: Sequence[Table] = Base.metadata.sorted_tables
    return {table.name: _copy_table(source, target, table) for table in tables}

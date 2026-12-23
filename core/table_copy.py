"""在两个数据库之间复制全部业务表，供数据库迁移与备份使用。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import Table, bindparam, select
from sqlalchemy.ext.asyncio import AsyncConnection

from core.database import Base

# asyncpg 单条语句最多支持 32767 个绑定参数
_MAX_PARAMETERS = 30000
_MAX_BATCH_ROWS = 500


def _self_references(table: Table) -> list[str]:
    """返回指向同一张表的可空外键列（如 ``server_instances.qb_server_id``）。"""
    return [
        key.parent.name
        for key in table.foreign_keys
        if key.column.table is table and key.parent.nullable
    ]


async def _copy_table(
    source: AsyncConnection, target: AsyncConnection, table: Table
) -> int:
    """分批复制单张表，返回行数。"""
    self_references = _self_references(table)
    primary_key = [column.name for column in table.primary_key.columns]
    # 被引用的行可能排在后面，先留空插入，全部插入后再回填
    postponed: list[dict[str, Any]] = []
    count = 0
    batch_size = max(1, min(_MAX_BATCH_ROWS, _MAX_PARAMETERS // len(table.columns)))

    result = await source.stream(select(table))
    async for batch in result.mappings().partitions(batch_size):
        rows = [dict(row) for row in batch]
        for row in rows:
            if any(row[name] is not None for name in self_references):
                postponed.append(
                    {f"_{name}": row[name] for name in primary_key + self_references}
                )
                row.update(dict.fromkeys(self_references))
        await target.execute(table.insert(), rows)
        count += len(rows)

    if postponed:
        await target.execute(
            table.update()
            .where(*(table.c[name] == bindparam(f"_{name}") for name in primary_key))
            .values({name: bindparam(f"_{name}") for name in self_references}),
            postponed,
        )
    return count


async def copy_all_tables(
    source: AsyncConnection, target: AsyncConnection
) -> dict[str, int]:
    """按外键依赖顺序复制全部业务表，返回各表行数。目标表必须为空。"""
    tables: Sequence[Table] = Base.metadata.sorted_tables
    return {table.name: await _copy_table(source, target, table) for table in tables}

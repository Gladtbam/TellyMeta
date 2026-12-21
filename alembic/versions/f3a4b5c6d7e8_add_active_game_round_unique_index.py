"""为 game_rounds 表新增同群仅允许单一进行中游戏局的部分唯一索引。

Revision ID: f3a4b5c6d7e8
Revises: e1f2a3b4c5d6
Create Date: 2026-12-21 22:18:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# Alembic 迁移版本标识
revision: str = "f3a4b5c6d7e8"
down_revision: str | Sequence[str] | None = "e1f2a3b4c5d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建同群单一活跃游戏局部分唯一索引（兼容 SQLite 与 PostgreSQL）。"""
    op.create_index(
        "uq_game_rounds_active_chat",
        "game_rounds",
        ["chat_id"],
        unique=True,
        sqlite_where=sa.text("status = 'active'"),
        postgresql_where=sa.text("status = 'active'"),
    )


def downgrade() -> None:
    """回滚删除同群单一活跃游戏局部分唯一索引。"""
    op.drop_index("uq_game_rounds_active_chat", table_name="game_rounds")

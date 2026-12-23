"""为 notification_routes 表新增管理员私聊的指定接收人列。

Revision ID: e8f9a0b1c2d3
Revises: d7e8f9a0b1c2
Create Date: 2026-12-23 14:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "e8f9a0b1c2d3"
down_revision: str | Sequence[str] | None = "d7e8f9a0b1c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增 admin_ids_json 列；存量路由保持为空，即仍发给全部管理员。"""
    op.add_column(
        "notification_routes", sa.Column("admin_ids_json", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    """移除 admin_ids_json 列。"""
    op.drop_column("notification_routes", "admin_ids_json")

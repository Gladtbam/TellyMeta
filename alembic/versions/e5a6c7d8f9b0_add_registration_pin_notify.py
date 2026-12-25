"""开放注册公告新增「置顶时通知所有成员」开关。

Revision ID: e5a6c7d8f9b0
Revises: d4f5b6c7e8a9
Create Date: 2026-12-24 23:55:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "e5a6c7d8f9b0"
down_revision: str | Sequence[str] | None = "d4f5b6c7e8a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增一列；现有服务器默认开启，与升级前的行为一致。"""
    op.add_column(
        "server_instances",
        sa.Column(
            "registration_pin_notify",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """删除该列。"""
    op.drop_column("server_instances", "registration_pin_notify")

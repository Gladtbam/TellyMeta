"""为 game_award_records 表补充延寿天数、流量字节数与媒体账号 ID 结构化追溯字段。

Revision ID: a4b5c6d7e8f9
Revises: f3a4b5c6d7e8
Create Date: 2026-12-21 23:05:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "a4b5c6d7e8f9"
down_revision: str | Sequence[str] | None = "f3a4b5c6d7e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """在 game_award_records 表新增延寿天数、实发流量字节数与目标媒体账号 ID 列。"""
    op.add_column(
        "game_award_records",
        sa.Column(
            "extend_days",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "game_award_records",
        sa.Column(
            "traffic_added_bytes",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "game_award_records",
        sa.Column("media_id", sa.String(length=128), nullable=True),
    )


def downgrade() -> None:
    """回滚移除 game_award_records 表新增的结构化实发值与媒体账号 ID 列。"""
    with op.batch_alter_table("game_award_records") as batch_op:
        batch_op.drop_column("media_id")
        batch_op.drop_column("traffic_added_bytes")
        batch_op.drop_column("extend_days")

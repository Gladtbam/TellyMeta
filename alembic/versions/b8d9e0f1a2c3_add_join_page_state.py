"""入群验证记录审批查询编号与须知的阅读进度。

Revision ID: b8d9e0f1a2c3
Revises: a7c8d9e0f1b2
Create Date: 2026-12-30 14:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "b8d9e0f1a2c3"
down_revision: str | Sequence[str] | None = "a7c8d9e0f1b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增审批查询编号、开始阅读的时间与是否已读完须知。"""
    for column in (
        sa.Column("join_query_id", sa.BigInteger(), nullable=True),
        sa.Column("reading_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "is_notice_read",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    ):
        op.add_column("pending_verifications", column)


def downgrade() -> None:
    """移除须知相关的列。"""
    for name in ("is_notice_read", "reading_started_at", "join_query_id"):
        op.drop_column("pending_verifications", name)

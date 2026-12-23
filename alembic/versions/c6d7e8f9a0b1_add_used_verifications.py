"""新增 used_verifications 表，记录已用于注册的外部验证。

Revision ID: c6d7e8f9a0b1
Revises: b5c6d7e8f9a0
Create Date: 2026-12-23 13:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from core.time_utils import UTCDateTime

# 修订版本标识（由 Alembic 使用）
revision: str = "c6d7e8f9a0b1"
down_revision: str | Sequence[str] | None = "b5c6d7e8f9a0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建 used_verifications 表。"""
    op.create_table(
        "used_verifications",
        sa.Column("server_id", sa.Integer(), nullable=False),
        sa.Column("verification_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("used_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["server_id"], ["server_instances.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("server_id", "verification_hash"),
    )


def downgrade() -> None:
    """删除 used_verifications 表。"""
    op.drop_table("used_verifications")

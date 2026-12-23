"""为 media_user 表新增管理员账号绑定标记与安全锁定状态。

Revision ID: b5c6d7e8f9a0
Revises: a4b5c6d7e8f9
Create Date: 2026-12-22 23:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from core.time_utils import UTCDateTime

# 修订版本标识（由 Alembic 使用）
revision: str = "b5c6d7e8f9a0"
down_revision: str | Sequence[str] | None = "a4b5c6d7e8f9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增 is_admin_bound、security_locked_at 与 security_lock_pending 列。"""
    op.add_column(
        "media_user",
        sa.Column(
            "is_admin_bound",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "media_user", sa.Column("security_locked_at", UTCDateTime(), nullable=True)
    )
    op.add_column(
        "media_user",
        sa.Column(
            "security_lock_pending",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """移除管理员账号绑定标记与安全锁定状态列。"""
    with op.batch_alter_table("media_user") as batch_op:
        batch_op.drop_column("security_lock_pending")
        batch_op.drop_column("security_locked_at")
        batch_op.drop_column("is_admin_bound")

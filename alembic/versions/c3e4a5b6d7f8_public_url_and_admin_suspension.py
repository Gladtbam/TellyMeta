"""新增媒体服务器对外地址与账号的管理员停用标记。

Revision ID: c3e4a5b6d7f8
Revises: b2d3f4a5c6e7
Create Date: 2026-12-24 22:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "c3e4a5b6d7f8"
down_revision: str | Sequence[str] | None = "b2d3f4a5c6e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增两列；对外地址留空时沿用原地址，现有账号均未被管理员停用。"""
    op.add_column("server_instances", sa.Column("public_url", sa.String(255)))
    op.add_column(
        "media_user",
        sa.Column(
            "is_admin_suspended",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """删除两列；已在媒体服务器上停用的账号保持停用，需在媒体服务器后台恢复。"""
    op.drop_column("media_user", "is_admin_suspended")
    op.drop_column("server_instances", "public_url")

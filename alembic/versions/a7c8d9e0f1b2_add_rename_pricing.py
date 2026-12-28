"""修改用户名按服务器定价，安全锁定的账号可以免费修改一次。

Revision ID: a7c8d9e0f1b2
Revises: f6b7d8e9a0c1
Create Date: 2026-12-28 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "a7c8d9e0f1b2"
down_revision: str | Sequence[str] | None = "f6b7d8e9a0c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增改名价格，并为仍处于安全锁定的账号补发免费机会。"""
    for column in (
        sa.Column(
            "rename_points_mode",
            sa.String(16),
            server_default=sa.text("'ratio'"),
            nullable=False,
        ),
        sa.Column(
            "rename_points_fixed",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "rename_points_ratio",
            sa.Float(),
            server_default=sa.text("0.2"),
            nullable=False,
        ),
    ):
        op.add_column("server_instances", column)
    op.add_column(
        "media_user",
        sa.Column(
            "free_rename",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.execute(
        sa.text(
            "UPDATE media_user SET free_rename = true "
            "WHERE security_locked_at IS NOT NULL"
        )
    )


def downgrade() -> None:
    """旧版本不认识改名的积分明细，改记为管理员调整并在说明中写明。"""
    op.execute(
        sa.text(
            "UPDATE score_records SET reason = 'admin', "
            "detail = substr('修改用户名 ' || detail, 1, 256) WHERE reason = 'rename'"
        )
    )
    op.drop_column("media_user", "free_rename")
    for name in ("rename_points_ratio", "rename_points_fixed", "rename_points_mode"):
        op.drop_column("server_instances", name)

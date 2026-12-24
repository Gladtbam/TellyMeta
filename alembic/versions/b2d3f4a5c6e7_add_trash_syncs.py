"""新增 TRaSH Guides 同步表。

Revision ID: b2d3f4a5c6e7
Revises: a1c2e3f4b5d6
Create Date: 2026-12-24 20:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "b2d3f4a5c6e7"
down_revision: str | Sequence[str] | None = "a1c2e3f4b5d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增同步表；升级后所有服务器都不同步。"""
    op.create_table(
        "trash_syncs",
        sa.Column(
            "server_id",
            sa.Integer(),
            sa.ForeignKey("server_instances.id", ondelete="CASCADE"),
            primary_key=True,
            autoincrement=False,
            nullable=False,
        ),
        sa.Column("settings_json", sa.Text(), nullable=False),
        sa.Column("managed_json", sa.Text(), nullable=False),
        sa.Column("revision", sa.String(64)),
        sa.Column("applied_at", sa.DateTime(timezone=True)),
        sa.Column("notified_revision", sa.String(64)),
        sa.Column("backup_json", sa.Text()),
    )


def downgrade() -> None:
    """删除同步选择与同步前的备份；已写入 Sonarr / Radarr 的配置不受影响。"""
    op.drop_table("trash_syncs")

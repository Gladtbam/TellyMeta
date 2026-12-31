"""记录用户上传的字幕，用于替换自己传过的文件。

Revision ID: c9e0f1a2b3d4
Revises: b8d9e0f1a2c3
Create Date: 2026-12-31 23:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "c9e0f1a2b3d4"
down_revision: str | Sequence[str] | None = "b8d9e0f1a2c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增字幕上传记录表。"""
    op.create_table(
        "subtitle_uploads",
        sa.Column("path_hash", sa.String(length=64), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["telegram_users.id"],
            name=op.f("fk_subtitle_uploads_user_id_telegram_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("path_hash", name=op.f("pk_subtitle_uploads")),
    )
    op.create_index(
        op.f("ix_subtitle_uploads_user_id"), "subtitle_uploads", ["user_id"]
    )


def downgrade() -> None:
    """移除字幕上传记录表。"""
    op.drop_index(op.f("ix_subtitle_uploads_user_id"), table_name="subtitle_uploads")
    op.drop_table("subtitle_uploads")

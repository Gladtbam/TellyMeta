"""新增盲盒记录。

Revision ID: a7c3e9d1b5f2
Revises: d0f1a2b3c4e5
Create Date: 2026-12-31 23:50:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "a7c3e9d1b5f2"
down_revision: str | Sequence[str] | None = "d0f1a2b3c4e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增盲盒记录表。"""
    op.create_table(
        "blind_boxes",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("price", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=True),
        sa.Column("label", sa.String(length=128), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("detail", sa.String(length=256), nullable=False),
        sa.Column("active_code_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["active_code_id"],
            ["active_codes.id"],
            name=op.f("fk_blind_boxes_active_code_id_active_codes"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_blind_boxes")),
    )
    op.create_index(op.f("ix_blind_boxes_status"), "blind_boxes", ["status"])
    op.create_index(op.f("ix_blind_boxes_user_id"), "blind_boxes", ["user_id"])


def downgrade() -> None:
    """移除全部盲盒记录；旧版本不认识这些积分明细，改记为管理员调整。"""
    op.execute(
        sa.text(
            "UPDATE score_records SET detail = substr('盲盒 ' || detail, 1, 256), "
            "reason = 'admin' WHERE reason IN ('blind_box', 'blind_box_prize')"
        )
    )
    op.drop_table("blind_boxes")

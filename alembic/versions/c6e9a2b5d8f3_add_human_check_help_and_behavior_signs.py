"""记录无法完成入群验证的求助，以及成员疑似自动操作的迹象。

Revision ID: c6e9a2b5d8f3
Revises: b5d8f1a4c7e2
Create Date: 2027-01-02 15:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "c6e9a2b5d8f3"
down_revision: str | Sequence[str] | None = "b5d8f1a4c7e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """正在进行的验证保持原来的时限。"""
    op.add_column(
        "pending_verifications",
        sa.Column(
            "is_help_requested",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.create_table(
        "behavior_signs",
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("samples_json", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("alerted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("user_id", "kind"),
    )


def downgrade() -> None:
    """等待管理员处理的验证改为按登记的时间到期。"""
    op.drop_table("behavior_signs")
    op.drop_column("pending_verifications", "is_help_requested")

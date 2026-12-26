"""入群申请先验证后批准，并累计验证失败次数。

Revision ID: f6b7d8e9a0c1
Revises: e5a6c7d8f9b0
Create Date: 2026-12-26 10:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "f6b7d8e9a0c1"
down_revision: str | Sequence[str] | None = "e5a6c7d8f9b0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """标记尚未入群的申请者，并新增验证失败次数表。"""
    op.add_column(
        "pending_verifications",
        sa.Column(
            "is_join_request",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.create_table(
        "verification_failures",
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("last_failed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_verification_failures")),
    )


def downgrade() -> None:
    """旧版本会把申请者当作已入群的成员处理，因此先删除其验证记录。"""
    op.drop_table("verification_failures")
    op.execute(
        sa.text("DELETE FROM pending_verifications WHERE is_join_request = true")
    )
    op.drop_column("pending_verifications", "is_join_request")

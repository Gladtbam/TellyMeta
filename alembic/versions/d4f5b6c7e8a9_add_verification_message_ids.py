"""入群验证记录新增私聊验证码与入群提示的消息 ID。

Revision ID: d4f5b6c7e8a9
Revises: c3e4a5b6d7f8
Create Date: 2026-12-24 23:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "d4f5b6c7e8a9"
down_revision: str | Sequence[str] | None = "c3e4a5b6d7f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增两列；升级时正在进行的验证没有这两个 ID，对应消息不会被清理。"""
    op.add_column(
        "pending_verifications", sa.Column("captcha_message_id", sa.BigInteger())
    )
    op.add_column(
        "pending_verifications", sa.Column("join_message_id", sa.BigInteger())
    )


def downgrade() -> None:
    """删除两列。"""
    op.drop_column("pending_verifications", "join_message_id")
    op.drop_column("pending_verifications", "captcha_message_id")

"""为 media_requests 表新增全部审核卡片的位置记录。

Revision ID: f9a0b1c2d3e4
Revises: e8f9a0b1c2d3
Create Date: 2026-12-23 16:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "f9a0b1c2d3e4"
down_revision: str | Sequence[str] | None = "e8f9a0b1c2d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增 review_cards_json 列；存量求片保持为空，仍按当前路由定位卡片。"""
    op.add_column(
        "media_requests", sa.Column("review_cards_json", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    """移除 review_cards_json 列；首张卡片的消息 ID 仍保留在 topic_message_id。"""
    op.drop_column("media_requests", "review_cards_json")

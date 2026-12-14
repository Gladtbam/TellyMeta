"""为 server_instances 表新增开放注册公告置顶开关与置顶消息追踪列

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2026-12-14 11:35:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订标识，供 Alembic 链式迁移使用
revision: str = "d0e1f2a3b4c5"
down_revision: str | Sequence[str] | None = "c9d0e1f2a3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """在 server_instances 表新增开放注册置顶公告开关及主群置顶消息追踪字段。"""
    with op.batch_alter_table("server_instances") as batch_op:
        batch_op.add_column(
            sa.Column(
                "registration_pin_announcement",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            )
        )
        batch_op.add_column(
            sa.Column(
                "registration_pin_chat_id",
                sa.BigInteger(),
                nullable=True,
            )
        )
        batch_op.add_column(
            sa.Column(
                "registration_pin_message_id",
                sa.BigInteger(),
                nullable=True,
            )
        )


def downgrade() -> None:
    """移除 server_instances 表中的开放注册置顶公告开关及追踪字段。"""
    with op.batch_alter_table("server_instances") as batch_op:
        batch_op.drop_column("registration_pin_message_id")
        batch_op.drop_column("registration_pin_chat_id")
        batch_op.drop_column("registration_pin_announcement")

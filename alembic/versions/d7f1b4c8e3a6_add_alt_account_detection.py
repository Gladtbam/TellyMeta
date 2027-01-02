"""记录登录设备的指纹与大小号提醒。

Revision ID: d7f1b4c8e3a6
Revises: c6e9a2b5d8f3
Create Date: 2027-01-02 19:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "d7f1b4c8e3a6"
down_revision: str | Sequence[str] | None = "c6e9a2b5d8f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """只新增数据表，已有数据不变。"""
    op.create_table(
        "login_devices",
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("fingerprint", "user_id"),
    )
    op.create_index(
        op.f("ix_login_devices_last_seen_at"), "login_devices", ["last_seen_at"]
    )
    op.create_table(
        "alt_alerts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(
            "is_cleared", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "alt_alert_members",
        sa.Column("alert_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column(
            "is_known_banned",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["alert_id"], ["alt_alerts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("alert_id", "user_id"),
    )
    op.create_index(
        op.f("ix_alt_alert_members_user_id"), "alt_alert_members", ["user_id"]
    )
    op.create_table(
        "group_bans",
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("user_id"),
    )


def downgrade() -> None:
    """因大小号被移出群组的人不再受保护，旧版本清理退群用户时会删除其媒体账号。"""
    op.drop_table("group_bans")
    op.drop_index(op.f("ix_alt_alert_members_user_id"), "alt_alert_members")
    op.drop_table("alt_alert_members")
    op.drop_table("alt_alerts")
    op.drop_index(op.f("ix_login_devices_last_seen_at"), "login_devices")
    op.drop_table("login_devices")

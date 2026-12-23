"""新增求片跟随、积分明细、片源报错与群内禁言表。

Revision ID: a1c2e3f4b5d6
Revises: f9a0b1c2d3e4
Create Date: 2026-12-23 21:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "a1c2e3f4b5d6"
down_revision: str | Sequence[str] | None = "f9a0b1c2d3e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _user_id_column(*, primary_key: bool = False) -> sa.Column[int]:
    return sa.Column(
        "user_id",
        sa.BigInteger(),
        sa.ForeignKey("telegram_users.id", ondelete="CASCADE"),
        primary_key=primary_key,
        nullable=False,
    )


def upgrade() -> None:
    """新增四张表，并为求片补充年份与简介；存量求片的年份与简介为空。"""
    op.add_column("media_requests", sa.Column("media_year", sa.Integer()))
    op.add_column("media_requests", sa.Column("overview", sa.Text()))

    op.create_table(
        "media_request_followers",
        sa.Column(
            "request_id",
            sa.Integer(),
            sa.ForeignKey("media_requests.id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        _user_id_column(primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_media_request_followers_user_id", "media_request_followers", ["user_id"]
    )

    op.create_table(
        "score_records",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        _user_id_column(),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("balance", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("detail", sa.String(256), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_score_records_user_id_id", "score_records", ["user_id", "id"]
    )
    op.create_index("ix_score_records_created_at", "score_records", ["created_at"])

    op.create_table(
        "media_issues",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        _user_id_column(),
        sa.Column(
            "server_id",
            sa.Integer(),
            sa.ForeignKey("server_instances.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("detail", sa.String(500), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reply", sa.String(300), nullable=False),
        sa.Column("handler_name", sa.String(128)),
        sa.Column("cards_json", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("handled_at", sa.DateTime(timezone=True)),
        # 编号写在管理员卡片的按钮中，删除后不能重用
        sqlite_autoincrement=True,
    )
    op.create_index("ix_media_issues_user_id", "media_issues", ["user_id"])
    op.create_index("ix_media_issues_status", "media_issues", ["status"])

    op.create_table(
        "group_mutes",
        sa.Column(
            "user_id",
            sa.BigInteger(),
            primary_key=True,
            autoincrement=False,
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    """删除四张表及其全部数据；积分余额不受影响。"""
    op.drop_table("group_mutes")
    op.drop_table("media_issues")
    op.drop_table("score_records")
    op.drop_table("media_request_followers")
    op.drop_column("media_requests", "overview")
    op.drop_column("media_requests", "media_year")

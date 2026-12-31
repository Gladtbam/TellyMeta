"""新增红包与抽奖。

Revision ID: d0f1a2b3c4e5
Revises: c9e0f1a2b3d4
Create Date: 2026-12-31 23:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "d0f1a2b3c4e5"
down_revision: str | Sequence[str] | None = "c9e0f1a2b3d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _group_message_columns() -> list[sa.Column]:
    """红包与抽奖在群里各有一张卡片。"""
    return [
        sa.Column("audience", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("topic_id", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    """新增红包、抽奖及其领取与中奖记录表。"""
    op.create_table(
        "red_packets",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("sender_id", sa.BigInteger(), nullable=False),
        sa.Column("sender_name", sa.String(length=64), nullable=False),
        sa.Column("is_system", sa.Boolean(), nullable=False),
        sa.Column("is_random", sa.Boolean(), nullable=False),
        sa.Column("note", sa.String(length=64), nullable=False),
        sa.Column("total_points", sa.Integer(), nullable=False),
        sa.Column("shares", sa.Integer(), nullable=False),
        sa.Column("amounts_json", sa.Text(), nullable=False),
        sa.Column("claimed_count", sa.Integer(), nullable=False),
        sa.Column("claimed_points", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        *_group_message_columns(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_red_packets")),
    )
    op.create_index(op.f("ix_red_packets_sender_id"), "red_packets", ["sender_id"])
    op.create_index(op.f("ix_red_packets_status"), "red_packets", ["status"])
    op.create_table(
        "red_packet_claims",
        sa.Column("packet_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("points", sa.Integer(), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["packet_id"],
            ["red_packets.id"],
            name=op.f("fk_red_packet_claims_packet_id_red_packets"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "packet_id", "user_id", name=op.f("pk_red_packet_claims")
        ),
    )
    op.create_table(
        "lotteries",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("creator_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sa.String(length=64), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("draw_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("max_entrants", sa.Integer(), nullable=False),
        sa.Column("entrant_count", sa.Integer(), nullable=False),
        *_group_message_columns(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lotteries")),
    )
    op.create_index(op.f("ix_lotteries_status"), "lotteries", ["status"])
    op.create_table(
        "lottery_prizes",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("lottery_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("label", sa.String(length=128), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("server_id", sa.Integer(), nullable=True),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["lottery_id"],
            ["lotteries.id"],
            name=op.f("fk_lottery_prizes_lottery_id_lotteries"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["server_instances.id"],
            name=op.f("fk_lottery_prizes_server_id_server_instances"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lottery_prizes")),
    )
    op.create_index(
        op.f("ix_lottery_prizes_lottery_id"), "lottery_prizes", ["lottery_id"]
    )
    op.create_table(
        "lottery_entries",
        sa.Column("lottery_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["lottery_id"],
            ["lotteries.id"],
            name=op.f("fk_lottery_entries_lottery_id_lotteries"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "lottery_id", "user_id", name=op.f("pk_lottery_entries")
        ),
    )
    op.create_table(
        "lottery_winners",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("lottery_id", sa.Integer(), nullable=False),
        sa.Column("prize_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("detail", sa.String(length=256), nullable=False),
        sa.Column("active_code_id", sa.Integer(), nullable=True),
        sa.Column("won_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["active_code_id"],
            ["active_codes.id"],
            name=op.f("fk_lottery_winners_active_code_id_active_codes"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["lottery_id"],
            ["lotteries.id"],
            name=op.f("fk_lottery_winners_lottery_id_lotteries"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["prize_id"],
            ["lottery_prizes.id"],
            name=op.f("fk_lottery_winners_prize_id_lottery_prizes"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lottery_winners")),
        # 每人每次抽奖最多中一份
        sa.UniqueConstraint(
            "lottery_id", "user_id", name=op.f("uq_lottery_winners_lottery_id")
        ),
    )
    op.create_index(op.f("ix_lottery_winners_user_id"), "lottery_winners", ["user_id"])


def downgrade() -> None:
    """移除红包与抽奖的全部记录；旧版本不认识这些积分明细，改记为管理员调整。"""
    op.execute(
        sa.text(
            "UPDATE score_records SET detail = substr("
            "CASE reason WHEN 'lottery' THEN '抽奖 ' ELSE '红包 ' END || detail, 1, 256"
            "), reason = 'admin' "
            "WHERE reason IN ('red_packet', 'red_packet_send', 'lottery')"
        )
    )
    op.drop_table("lottery_winners")
    op.drop_table("lottery_entries")
    op.drop_table("lottery_prizes")
    op.drop_table("lotteries")
    op.drop_table("red_packet_claims")
    op.drop_table("red_packets")

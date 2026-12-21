"""add game_rounds and game_award_records tables for chat drop mini-games

Revision ID: e1f2a3b4c5d6
Revises: d0e1f2a3b4c5
Create Date: 2026-12-21 20:45:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from core.time_utils import UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "e1f2a3b4c5d6"
down_revision: str | Sequence[str] | None = "d0e1f2a3b4c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增限时小游戏单局记录表与获奖/补领记录表。"""
    op.create_table(
        "game_rounds",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("game_type", sa.String(length=32), nullable=False),
        sa.Column(
            "trigger_source",
            sa.String(length=16),
            server_default=sa.text("'chat_drop'"),
            nullable=False,
        ),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("topic_id", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'active'"),
            nullable=False,
        ),
        sa.Column(
            "state_json",
            sa.Text(),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column(
            "config_snapshot_json",
            sa.Text(),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("triggered_by_user_id", sa.BigInteger(), nullable=True),
        sa.Column("started_at", UTCDateTime(), nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=False),
        sa.Column("ended_at", UTCDateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_game_rounds_game_type", "game_rounds", ["game_type"])
    op.create_index("ix_game_rounds_chat_id", "game_rounds", ["chat_id"])
    op.create_index("ix_game_rounds_status", "game_rounds", ["status"])
    op.create_index("ix_game_rounds_started_at", "game_rounds", ["started_at"])

    op.create_table(
        "game_award_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("round_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "rank",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("elapsed_seconds", sa.Float(), nullable=True),
        sa.Column("reward_category", sa.String(length=16), nullable=False),
        sa.Column(
            "reward_label",
            sa.String(length=64),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column("reward_summary", sa.String(length=256), nullable=False),
        sa.Column(
            "points_delta",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("server_id", sa.Integer(), nullable=True),
        sa.Column("active_code_id", sa.Integer(), nullable=True),
        sa.Column(
            "claim_status",
            sa.String(length=16),
            server_default=sa.text("'delivered'"),
            nullable=False,
        ),
        sa.Column("claim_expires_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["round_id"], ["game_rounds.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["telegram_users.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["server_id"], ["server_instances.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["active_code_id"], ["active_codes.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_game_award_records_round_id", "game_award_records", ["round_id"]
    )
    op.create_index("ix_game_award_records_user_id", "game_award_records", ["user_id"])
    op.create_index(
        "ix_game_award_records_claim_status", "game_award_records", ["claim_status"]
    )
    op.create_index(
        "ix_game_award_records_created_at", "game_award_records", ["created_at"]
    )


def downgrade() -> None:
    """回滚删除获奖记录表与游戏局表。"""
    op.drop_index("ix_game_award_records_created_at", table_name="game_award_records")
    op.drop_index(
        "ix_game_award_records_claim_status", table_name="game_award_records"
    )
    op.drop_index("ix_game_award_records_user_id", table_name="game_award_records")
    op.drop_index("ix_game_award_records_round_id", table_name="game_award_records")
    op.drop_table("game_award_records")

    op.drop_index("ix_game_rounds_started_at", table_name="game_rounds")
    op.drop_index("ix_game_rounds_status", table_name="game_rounds")
    op.drop_index("ix_game_rounds_chat_id", table_name="game_rounds")
    op.drop_index("ix_game_rounds_game_type", table_name="game_rounds")
    op.drop_table("game_rounds")

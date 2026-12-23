"""为密钥加密加宽相关列，并以哈希列校验 Webhook Token。

本迁移只调整表结构；明文由程序在配置 ``encryption_key`` 后于启动时加密。

Revision ID: d7e8f9a0b1c2
Revises: c6d7e8f9a0b1
Create Date: 2026-12-23 15:30:00.000000
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from core.crypto import decrypt_secret

# 修订版本标识（由 Alembic 使用）
revision: str = "d7e8f9a0b1c2"
down_revision: str | Sequence[str] | None = "c6d7e8f9a0b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_servers = sa.table(
    "server_instances",
    sa.column("id", sa.Integer),
    sa.column("api_key", sa.Text),
    sa.column("webhook_token", sa.Text),
    sa.column("webhook_token_hash", sa.String),
)
_configs = sa.table(
    "bot_configurations", sa.column("key", sa.String), sa.column("value", sa.Text)
)
_SECRET_CONFIG_KEYS = (
    "system:ai_api_key",
    "system:tmdb_api_key",
    "system:tvdb_api_key",
)


def upgrade() -> None:
    """加宽密钥列，新增并回填 ``webhook_token_hash``。"""
    with op.batch_alter_table("bot_configurations") as batch_op:
        batch_op.alter_column(
            "value",
            existing_type=sa.String(255),
            type_=sa.Text(),
            existing_nullable=False,
        )
    with op.batch_alter_table("server_instances") as batch_op:
        batch_op.add_column(
            sa.Column("webhook_token_hash", sa.String(64), nullable=True)
        )
        batch_op.alter_column(
            "api_key",
            existing_type=sa.String(255),
            type_=sa.Text(),
            existing_nullable=True,
        )
        batch_op.alter_column(
            "webhook_token",
            existing_type=sa.String(64),
            type_=sa.Text(),
            existing_nullable=False,
        )
        batch_op.drop_constraint("uq_server_instances_webhook_token", type_="unique")

    conn = op.get_bind()
    for server_id, token in conn.execute(
        sa.select(_servers.c.id, _servers.c.webhook_token)
    ).all():
        conn.execute(
            sa.update(_servers)
            .where(_servers.c.id == server_id)
            .values(webhook_token_hash=hashlib.sha256(token.encode()).hexdigest())
        )

    with op.batch_alter_table("server_instances") as batch_op:
        batch_op.alter_column(
            "webhook_token_hash", existing_type=sa.String(64), nullable=False
        )
        batch_op.create_unique_constraint(
            "uq_server_instances_webhook_token_hash", ["webhook_token_hash"]
        )


def downgrade() -> None:
    """解密全部密钥后恢复原表结构；已加密的数据库须配置正确的 ``encryption_key``。"""
    conn = op.get_bind()
    for server_id, api_key, token in conn.execute(
        sa.select(_servers.c.id, _servers.c.api_key, _servers.c.webhook_token)
    ).all():
        conn.execute(
            sa.update(_servers)
            .where(_servers.c.id == server_id)
            .values(
                api_key=None if api_key is None else decrypt_secret(api_key),
                webhook_token=decrypt_secret(token),
            )
        )
    for key, value in conn.execute(
        sa.select(_configs.c.key, _configs.c.value).where(
            _configs.c.key.in_(_SECRET_CONFIG_KEYS)
        )
    ).all():
        conn.execute(
            sa.update(_configs)
            .where(_configs.c.key == key)
            .values(value=decrypt_secret(value))
        )

    with op.batch_alter_table("server_instances") as batch_op:
        batch_op.drop_constraint(
            "uq_server_instances_webhook_token_hash", type_="unique"
        )
        batch_op.drop_column("webhook_token_hash")
        batch_op.alter_column(
            "webhook_token",
            existing_type=sa.Text(),
            type_=sa.String(64),
            existing_nullable=False,
        )
        batch_op.alter_column(
            "api_key",
            existing_type=sa.Text(),
            type_=sa.String(255),
            existing_nullable=True,
        )
        batch_op.create_unique_constraint(
            "uq_server_instances_webhook_token", ["webhook_token"]
        )
    with op.batch_alter_table("bot_configurations") as batch_op:
        batch_op.alter_column(
            "value",
            existing_type=sa.Text(),
            type_=sa.String(255),
            existing_nullable=False,
        )

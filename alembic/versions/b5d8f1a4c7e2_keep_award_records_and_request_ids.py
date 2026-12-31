"""求片编号不再重用，小游戏获奖记录不随成员离群删除。

Revision ID: b5d8f1a4c7e2
Revises: a7c3e9d1b5f2
Create Date: 2027-01-01 01:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# 修订版本标识（由 Alembic 使用）
revision: str = "b5d8f1a4c7e2"
down_revision: str | Sequence[str] | None = "a7c3e9d1b5f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NAMING = {"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}
_USER_FK = "fk_game_award_records_user_id_telegram_users"


def _is_sqlite() -> bool:
    return op.get_bind().dialect.name == "sqlite"


def _rebuild_requests(*, autoincrement: bool) -> None:
    """SQLite 只能通过重建表来改变编号方式；其他数据库的编号本来就不会重用。"""
    if _is_sqlite():
        with op.batch_alter_table(
            "media_requests",
            recreate="always",
            table_kwargs={"sqlite_autoincrement": autoincrement},
        ):
            pass


def upgrade() -> None:
    """成员离群后保留获奖记录，否则重新入群就能清零当天的获奖次数。"""
    if _is_sqlite():
        with op.batch_alter_table(
            "game_award_records", naming_convention=_NAMING
        ) as batch_op:
            batch_op.drop_constraint(_USER_FK, type_="foreignkey")
    else:
        # 外键的名字取决于建表时的程序版本，以数据库中的为准
        for key in sa.inspect(op.get_bind()).get_foreign_keys("game_award_records"):
            if key["constrained_columns"] == ["user_id"] and key["name"]:
                op.drop_constraint(
                    key["name"], "game_award_records", type_="foreignkey"
                )
    _rebuild_requests(autoincrement=True)


def downgrade() -> None:
    """恢复外键前，先删除已离群成员的获奖记录。"""
    _rebuild_requests(autoincrement=False)
    op.execute(
        sa.text(
            "DELETE FROM game_award_records "
            "WHERE user_id NOT IN (SELECT id FROM telegram_users)"
        )
    )
    with op.batch_alter_table("game_award_records") as batch_op:
        batch_op.create_foreign_key(
            op.f(_USER_FK), "telegram_users", ["user_id"], ["id"], ondelete="CASCADE"
        )

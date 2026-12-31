"""数据库表结构的升级。"""

from pathlib import Path

from alembic.config import Config

from alembic import command

ROOT_DIR = Path(__file__).resolve().parent.parent


def alembic_config(url: str) -> Config:
    """返回指向给定数据库的 Alembic 配置。"""
    config = Config(str(ROOT_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    # 密码经 URL 编码后可能含有 %，写入 ini 选项会被当作插值符，因此放在 attributes 中
    config.attributes["sqlalchemy.url"] = url
    return config


def upgrade_schema(url: str) -> None:
    """将数据库的表结构升级到当前程序的版本。"""
    command.upgrade(alembic_config(url), "head")

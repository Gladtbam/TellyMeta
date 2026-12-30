import asyncio
import os
import sys
from logging.config import fileConfig

from sqlalchemy import create_engine, pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

sys.path.append(os.getcwd())

import models.orm
from core.database import DATABASE_URL, get_sync_database_url, is_sqlite_url

def include_object(object, name, type_, reflected, compare_to):
    # 如果是 apscheduler_jobs 表，直接忽略
    if type_ == "table" and name == "apscheduler_jobs":
        return False
    return True

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config
# 允许外部脚本通过 config.attributes["sqlalchemy.url"] 指定目标库迁移地址
_target_url = config.attributes.get("sqlalchemy.url") or DATABASE_URL
# ConfigParser 会将 % 视为插值符，密码经 URL 编码后可能包含 %，需转义为 %%
config.set_main_option("sqlalchemy.url", _target_url.replace("%", "%%"))

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
target_metadata = models.orm.Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=is_sqlite_url(_target_url),
        include_object=include_object,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    if is_sqlite_url(_target_url):
        # 使用自带的 sqlite3：只安装 PostgreSQL 驱动时，也要能升级旧版本的备份
        engine = create_engine(
            get_sync_database_url(_target_url), poolclass=pool.NullPool
        )
        with engine.connect() as connection:
            do_run_migrations(connection)
        return

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

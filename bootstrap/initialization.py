import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

from alembic.config import Config
from loguru import logger
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from telethon.errors import RPCError

from alembic import command
from core.config import get_settings
from core.crypto import SecretKeyError, is_encryption_enabled
from core.database import (
    DATABASE_URL,
    IS_SQLITE,
    async_engine,
    async_session,
)
from core.telegram_manager import TelethonClientWarper
from repositories.config_repo import ConfigRepository
from repositories.secret_repo import SecretRepository
from repositories.telegram_repo import TelegramRepository
from services.backup_service import BACKUP_DIR

settings = get_settings()


def run_db_migrations():
    """
    在程序启动时自动执行 alembic upgrade head
    """
    try:
        base_dir = Path(__file__).resolve().parent.parent
        alembic_cfg_path = base_dir / "alembic.ini"
        script_location = base_dir / "alembic"

        if not alembic_cfg_path.exists():
            logger.warning("找不到 alembic.ini，跳过自动迁移: {}", alembic_cfg_path)
            return

        logger.info("正在检查并执行数据库迁移...")

        alembic_cfg = Config(str(alembic_cfg_path))
        alembic_cfg.set_main_option("script_location", str(script_location))

        # ConfigParser 会将 % 视为插值符，密码经 URL 编码后可能包含 %，需转义为 %%
        alembic_cfg.set_main_option("sqlalchemy.url", DATABASE_URL.replace("%", "%%"))

        command.upgrade(alembic_cfg, "head")

        logger.info("数据库迁移检查完成。")

    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("数据库自动迁移失败: {}", e)
        sys.exit(1)


def check_required_settings():
    """检查启动必须的配置项"""
    missing = []
    if not settings.telegram_api_id:
        missing.append("telegram_api_id")
    if not settings.telegram_api_hash:
        missing.append("telegram_api_hash")
    if not settings.telegram_bot_token:
        missing.append("telegram_bot_token")
    if not settings.telegram_bot_name:
        missing.append("telegram_bot_name")
    if not settings.telegram_chat_id:
        missing.append("telegram_chat_id")
    if not settings.telegram_webapp_url:
        missing.append("telegram_webapp_url")

    if missing:
        logger.error("❌ 启动失败：缺少必要的配置项: {}", ", ".join(missing))
        logger.error("请在 .env 文件或环境变量中填入这些配置。")
        sys.exit(
            textwrap.dedent(f"""\
            ==================================================================
            |                      错误提示                       |
            ==================================================================
            | 启动失败：缺少必要的配置项: {", ".join(missing)}。
            | 请在 .env 文件或环境变量中填入这些配置。
            ==================================================================
            """)
        )
    else:
        logger.info("所有必要的配置项均已设置。")


def check_sqlite_version():
    """检查SQLite版本，确保其支持所需的功能"""
    min_required_version = (3, 35, 0)  # 需要支持的最低版本
    version = sqlite3.sqlite_version_info
    if version < min_required_version:
        logger.error(
            "SQLite 版本过低，当前版本为 {}。请升级到 3.35.0 或更高版本以支持所需功能。",
            sqlite3.sqlite_version,
        )
        sys.exit(
            textwrap.dedent(f"""\
            ==================================================================
            |                      错误提示                       |
            ==================================================================
            | SQLite 版本过低，当前版本为 {sqlite3.sqlite_version}。
            | 请升级到 3.35.0 或更高版本以支持所需功能。
            | 你可以访问 https://www.sqlite.org/download.html 下载最新版本。
            | 如果你使用的是系统自带的 SQLite，请参考以下命令进行升级：
            | - 对于 Debian/Ubuntu 系统：
            |     sudo apt-get update
            |     sudo apt-get install sqlite3
            | - 对于 CentOS/RHEL 系统：
            |     sudo yum update
            |     sudo yum install sqlite3
            | - 对于 macOS 系统（使用 Homebrew）：
            |     brew update
            |     brew upgrade sqlite3
            ==================================================================
            """)
        )
    else:
        logger.info("SQLite 版本检查通过，当前版本为 {}。", sqlite3.sqlite_version)


async def protect_stored_secrets() -> None:
    """确认数据库中的密钥可以解密，并将明文或使用旧主密钥的密文改用当前主密钥加密。

    主密钥缺失、格式错误或不匹配时退出程序且不修改任何数据，避免以错误的密钥继续写入。
    """
    try:
        async with async_session() as session:
            encrypted, rotated = await SecretRepository(session).protect_all()
        enabled = is_encryption_enabled()
    except SecretKeyError as exc:
        logger.error("❌ 启动失败：{}", exc)
        sys.exit(
            textwrap.dedent(f"""\
            ==================================================================
            |                      错误提示                       |
            ==================================================================
            | 启动失败：{exc}。
            | 请在 .env 中填回原来的 encryption_key 后重新启动，数据库未作任何修改。
            | 如果主密钥已经丢失，请按文档重置：
            | https://gladtbam.github.io/TellyMeta/ops/encryption
            ==================================================================
            """)
        )

    if not enabled:
        logger.warning(
            "未设置 encryption_key，API Key 等密钥将以明文保存在数据库中，建议启用加密："
            "https://gladtbam.github.io/TellyMeta/ops/encryption"
        )
        return
    if rotated:
        logger.warning(
            "已改用新的主密钥加密 {} 项密钥。使用旧主密钥的备份仍需要旧主密钥才能恢复",
            rotated,
        )
    if encrypted:
        logger.warning(
            "已加密 {} 项明文密钥。{} 中更早的备份仍包含明文，确认运行正常后请自行删除",
            encrypted,
            BACKUP_DIR,
        )
    if IS_SQLITE:
        await _purge_old_secrets()


async def _purge_old_secrets() -> None:
    """清除加密前的旧值；上次加密后未能完成清理时也会继续。"""
    key = ConfigRepository.KEY_SECRET_PURGE_PENDING
    async with async_session() as session:
        is_pending = await ConfigRepository(session).get_settings(key) == "true"
    # VACUUM 需要独占数据库，不能在会话打开期间执行
    if is_pending and await _purge_sqlite_free_pages():
        async with async_session() as session:
            await ConfigRepository(session).set_settings(key, "false")


async def _purge_sqlite_free_pages() -> bool:
    """重建 SQLite 文件以清除空闲页中残留的旧值，否则备份会一并复制这些内容。"""
    try:
        engine = async_engine.execution_options(isolation_level="AUTOCOMMIT")
        async with engine.connect() as conn:
            await conn.execute(text("VACUUM"))
            await conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
    except SQLAlchemyError as exc:
        logger.error("清理数据库文件中的旧密钥残留失败，下次启动时重试: {}", exc)
        return False
    return True


def check_mkvtoolnix() -> bool:
    """检查mkvtoolnix是否安装"""
    try:
        subprocess.run(
            ["mkvmerge", "--version"],
            check=True,
            capture_output=True,
        )
        logger.info("mkvtoolnix 检查通过。")
        return True
    except subprocess.CalledProcessError:
        logger.error("mkvtoolnix 检查失败：命令执行返回非零状态。")
        return False
    except FileNotFoundError:
        logger.error("mkvtoolnix 检查失败：未找到 mkvmerge 命令，请确认是否已安装。")
        return False
    except PermissionError:
        logger.error(
            "mkvtoolnix 检查失败：没有执行 mkvmerge 的权限 (Permission denied)。"
        )
        return False
    except (OSError, subprocess.SubprocessError) as e:
        logger.error(t"mkvtoolnix 检查时发生未知异常：{e}")
        return False


async def initialize_admin(
    session: AsyncSession, telethon_client: TelethonClientWarper
) -> tuple[set[int], int | None]:
    """返回全部 Bot 管理员与群组创建者的 ID。

    创建者始终拥有管理员权限：群组转让后，新的创建者会在下次启动时自动获得权限；
    原创建者的权限保留，可在小程序的「管理员」页面撤销。
    """
    repo = TelegramRepository(session)
    admin_ids = set(await repo.get_admins())
    creator_id = None
    try:
        admins = await telethon_client.get_chat_admins()
        creator_id = next((a.user.id for a in admins if a.is_creator), None)
    except (RPCError, ValueError, OSError) as exc:
        logger.warning("查询群组创建者失败: {}", exc)

    if creator_id is not None and creator_id not in admin_ids:
        await repo.toggle_admin(creator_id, is_admin=True)
        admin_ids.add(creator_id)
        logger.warning("群组创建者 {} 已自动成为 Bot 管理员", creator_id)
    if not admin_ids:
        logger.error(
            "没有任何管理员：无法获取群组创建者，请确保机器人已加入群组并具有足够权限，然后重启程序"
        )
    return admin_ids, creator_id

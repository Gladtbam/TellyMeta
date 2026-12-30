"""模拟一次真实部署：每条命令在独立进程中运行，使用独立的数据目录与数据库。

作为模块运行时（``python -m tests.deployment <命令>``）在该部署内执行检查操作。
"""

import asyncio
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet
from sqlalchemy import NullPool, create_engine, text

ROOT = Path(__file__).resolve().parent.parent

AI_KEY = "sk-proj-" + "Z" * 200
TMDB_KEY = "eyJhbGciOi" + "T" * 200
# (名称, 类型, API Key 或密码, Webhook Token)
SERVERS = [
    ("影院", "emby", "emby-secret-0123456789abcdef", "tokenOne" + "A" * 35),
    ("剧集", "sonarr", "sonarr-secret-" + "x" * 200, "tokenTwo" + "B" * 35),
    ("下载", "qbittorrent", "qb-pass-密码-9876", "tokenThr" + "C" * 35),
]
PLAINTEXT_SECRETS = [AI_KEY, TMDB_KEY, *(s for row in SERVERS for s in row[2:])]
# 形似密文的普通配置，不能被当成密钥处理
LOOKALIKE = "enc:v1:not-a-secret"

OLD_KEY, NEW_KEY = (Fernet.generate_key().decode() for _ in range(2))

# 加密功能加入之前的数据库版本
BEFORE_ENCRYPTION = "c6d7e8f9a0b1"


class Deployment:
    """一套独立的数据目录与数据库。"""

    def __init__(self, directory: Path, database_url: str = "") -> None:
        self.directory = directory
        self.database_url = database_url
        # PostgreSQL 版不安装 SQLite 驱动，备份与恢复也不能用到它
        self.missing_drivers = ["aiosqlite"] if database_url else []
        self.key = ""
        self.copy_dir = ""
        sync_url = database_url or f"sqlite:///{directory / 'tellymeta.db'}"
        self._engine = create_engine(sync_url, poolclass=NullPool)

    def run(
        self, module: str, *args: str, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        """在独立进程中运行 Python 模块。"""
        result = self._execute("-m", module, *args)
        assert not check or result.returncode == 0, result.stdout + result.stderr
        return result

    def run_code(self, code: str) -> subprocess.CompletedProcess[str]:
        """在独立进程中运行一段代码，不检查结果。"""
        return self._execute("-c", code)

    def _execute(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        env = os.environ | {
            "DATA_DIR": str(self.directory),
            "LOG_DIR": str(self.directory / "logs"),
            "LOG_LEVEL": "INFO",
            "DATABASE_URL": self.database_url,
            "ENCRYPTION_KEY": self.key,
            "BACKUP_COPY_DIR": self.copy_dir,
        }
        if self.missing_drivers:
            env["PYTHONPATH"] = str(self._hide_drivers())
        return subprocess.run(
            [sys.executable, *arguments],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def _hide_drivers(self) -> Path:
        """用同名模块遮住数据库驱动，效果与没有安装相同。"""
        directory = self.directory / "missing-drivers"
        directory.mkdir(exist_ok=True)
        for name in self.missing_drivers:
            error = f"ModuleNotFoundError('No module named {name}', name='{name}')"
            (directory / f"{name}.py").write_text(f"raise {error}\n", encoding="utf-8")
        return directory

    def backup(self, *, check: bool = True) -> subprocess.CompletedProcess[str]:
        """手动备份，额外备份目录视为另一块磁盘。"""
        return self.run(__name__, "as-other-disk", "scripts.backup_db", check=check)

    def alembic(self, *args: str, check: bool = True) -> str:
        result = self.run("alembic", *args, check=check)
        return result.stdout + result.stderr

    def protect(self, *, check: bool = True) -> subprocess.CompletedProcess[str]:
        """执行启动时的密钥检查与加密。"""
        return self.run(__name__, "protect", check=check)

    def read(self) -> dict[str, Any]:
        """通过应用自身的读取路径取回全部密钥。"""
        return json.loads(self.run(__name__, "read").stdout.splitlines()[-1])

    def query(self, sql: str, **params: Any) -> list[tuple[Any, ...]]:
        with self._engine.begin() as connection:
            result = connection.execute(text(sql), params)
            return [tuple(row) for row in result] if result.returns_rows else []

    def seed(self) -> None:
        """在当前数据库版本中写入服务器、用户与配置。"""
        for index, (name, kind, api_key, token) in enumerate(SERVERS, start=1):
            self.query(
                "INSERT INTO server_instances (id, name, server_type, url, api_key,"
                " webhook_token, registration_mode, registration_count_limit,"
                " registration_time_limit) VALUES (:id, :name, :kind,"
                " 'http://127.0.0.1:1', :api_key, :token, 'default', 0, '0')",
                id=index, name=name, kind=kind, api_key=api_key, token=token,
            )  # fmt: skip
        self.query(
            "INSERT INTO telegram_users (id, score, checkin_count,"
            " consecutive_checkin_count, warning_count, last_checkin)"
            " VALUES (7, 5, 0, 0, 0, CURRENT_TIMESTAMP)"
        )
        self.query(
            "INSERT INTO media_user (id, server_id, media_id, media_name, expires_at)"
            " VALUES (7, 1, 'm', 'u7', CURRENT_TIMESTAMP)"
        )
        for key, value in {
            "system:ai_api_key": AI_KEY,
            "system:tmdb_api_key": TMDB_KEY,
            "system:tvdb_api_key": "",
            "system:ai_model": LOOKALIKE,
        }.items():
            self.query(
                "INSERT INTO bot_configurations (key, value) VALUES (:key, :value)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                key=key, value=value,
            )  # fmt: skip

    def stored_secrets(self) -> list[str]:
        """数据库中实际保存的内容，未经解密。"""
        rows = self.query(
            "SELECT api_key, webhook_token FROM server_instances ORDER BY id"
        )
        rows += self.query(
            "SELECT value FROM bot_configurations"
            " WHERE key IN ('system:ai_api_key', 'system:tmdb_api_key') ORDER BY key"
        )
        return [value for row in rows for value in row]

    def user_counts(self) -> tuple[int, int]:
        ((users,),) = self.query("SELECT count(*) FROM telegram_users")
        ((accounts,),) = self.query("SELECT count(*) FROM media_user")
        return users, accounts


def leaked_secrets(directory: Path, pattern: str) -> list[str]:
    """返回数据库文件中能直接搜到的明文密钥。"""
    files = [path for path in directory.glob(pattern) if path.is_file()]
    assert files
    content = b"".join(path.read_bytes() for path in files)
    return [secret for secret in PLAINTEXT_SECRETS if secret.encode() in content]


async def _read() -> dict[str, Any]:
    from core.database import async_session
    from repositories.config_repo import ConfigRepository
    from repositories.server_repo import ServerRepository

    async with async_session() as session:
        await ConfigRepository.load_all_to_cache(session)
        repo = ServerRepository(session)
        servers = sorted(await repo.get_all(), key=lambda server: server.id)
        found = [await repo.get_by_token(server.webhook_token) for server in servers]
        by_hash = await repo.get_by_token(servers[0].webhook_token_hash)
        return {
            "servers": [[s.api_key, s.webhook_token] for s in servers],
            "found_by_token": [server and server.id for server in found],
            "found_by_hash": by_hash is not None,
            "ai_key": ConfigRepository.cache[ConfigRepository.KEY_AI_API_KEY],
            "tmdb_key": ConfigRepository.cache[ConfigRepository.KEY_TMDB_API_KEY],
            "tvdb_key": ConfigRepository.cache[ConfigRepository.KEY_TVDB_API_KEY],
            "ai_model": ConfigRepository.cache[ConfigRepository.KEY_AI_MODEL],
        }


EXPECTED_READ = {
    "servers": [[api_key, token] for *_, api_key, token in SERVERS],
    "found_by_token": [1, 2, 3],
    "found_by_hash": False,
    "ai_key": AI_KEY,
    "tmdb_key": TMDB_KEY,
    "tvdb_key": "",
    "ai_model": LOOKALIKE,
}


def main() -> None:
    match sys.argv[1]:
        case "protect":
            from bootstrap.initialization import protect_stored_secrets

            asyncio.run(protect_stored_secrets())
        case "backup":
            from services import backup_service as backup

            backup._is_on_data_disk = lambda _directory: False
            print(asyncio.run(backup.backup_database()))
        case "as-other-disk":
            # 测试目录都在同一块磁盘上，将额外备份目录视为已挂载的另一块磁盘
            from services import backup_service as backup

            backup._is_on_data_disk = lambda _directory: False
            sys.argv = sys.argv[2:]
            runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
        case "read":
            print(json.dumps(asyncio.run(_read())))
        case command:
            raise SystemExit(f"未知命令: {command}")


if __name__ == "__main__":
    main()

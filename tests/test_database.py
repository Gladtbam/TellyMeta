"""数据库迁移、密钥加密与备份。

SQLite 始终测试；设置 ``TEST_POSTGRES_URL``（``postgresql+psycopg://`` 开头，
账号需要有建库权限）后同时测试 PostgreSQL。
"""

import os
import sqlite3
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, make_url, text

from tests.deployment import (
    BEFORE_ENCRYPTION,
    EXPECTED_READ,
    LOOKALIKE,
    PLAINTEXT_SECRETS,
    SERVERS,
    Deployment,
)

POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL", "")
OLD_KEY, NEW_KEY = (Fernet.generate_key().decode() for _ in range(2))
SECRET_COUNT = len(PLAINTEXT_SECRETS)


@pytest.fixture
def sqlite(tmp_path: Path) -> Deployment:
    return Deployment(tmp_path)


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgresql",
            marks=pytest.mark.skipif(
                not POSTGRES_URL, reason="未设置 TEST_POSTGRES_URL"
            ),
        ),
    ]
)
def deployment(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Deployment]:
    if request.param == "sqlite":
        yield Deployment(tmp_path)
        return
    name = f"tellymeta_test_{uuid.uuid4().hex[:12]}"
    server = create_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
    with server.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(POSTGRES_URL).set(database=name)
    try:
        yield Deployment(tmp_path, url.render_as_string(hide_password=False))
    finally:
        with server.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        server.dispose()


def leaked_secrets(directory: Path, pattern: str) -> list[str]:
    """返回数据库文件中能直接搜到的明文密钥。"""
    files = [path for path in directory.glob(pattern) if path.is_file()]
    assert files
    content = b"".join(path.read_bytes() for path in files)
    return [secret for secret in PLAINTEXT_SECRETS if secret.encode() in content]


def test_migrations_match_models(deployment: Deployment):
    """全新安装的表结构与模型一致，且最近一次迁移可以回退。"""
    deployment.alembic("upgrade", "head")
    assert "No new upgrade operations" in deployment.alembic("check")
    deployment.alembic("downgrade", "-1")
    deployment.alembic("upgrade", "head")
    assert "No new upgrade operations" in deployment.alembic("check")


def test_upgrade_encrypt_rotate_and_downgrade(deployment: Deployment):
    routes_sql = "SELECT category, target_type FROM notification_routes ORDER BY 1, 2"
    deployment.alembic("upgrade", BEFORE_ENCRYPTION)
    deployment.seed()
    routes = deployment.query(routes_sql)
    assert routes

    deployment.alembic("upgrade", "head")
    assert "未设置 encryption_key" in deployment.protect().stderr
    assert deployment.read() == EXPECTED_READ
    assert deployment.query(routes_sql) == routes
    assert deployment.user_counts() == (1, 1)

    deployment.key = OLD_KEY
    assert f"已加密 {SECRET_COUNT} 项" in deployment.protect().stderr
    encrypted = deployment.stored_secrets()
    assert len(encrypted) == SECRET_COUNT
    assert all(value.startswith("enc:v1:") for value in encrypted)
    assert deployment.read() == EXPECTED_READ
    assert "已加密" not in deployment.protect().stderr
    assert deployment.stored_secrets() == encrypted, "重复启动不应改写密文"

    for wrong_key in ("", NEW_KEY, "not-a-key"):
        deployment.key = wrong_key
        refused = deployment.protect(check=False)
        assert refused.returncode == 1
        assert "启动失败" in refused.stderr
        output = refused.stdout + refused.stderr
        assert not [secret for secret in PLAINTEXT_SECRETS if secret in output]
    assert deployment.stored_secrets() == encrypted, "主密钥错误时不能改动数据"

    deployment.key = f"{NEW_KEY}, {OLD_KEY}"
    assert f"新的主密钥加密 {SECRET_COUNT} 项" in deployment.protect().stderr
    deployment.key = NEW_KEY
    assert deployment.read() == EXPECTED_READ

    deployment.key = ""
    deployment.alembic("downgrade", BEFORE_ENCRYPTION, check=False)
    deployment.key = NEW_KEY
    assert deployment.read() == EXPECTED_READ, "没有主密钥时回退应中止且不损坏数据"

    deployment.alembic("downgrade", BEFORE_ENCRYPTION)
    restored = deployment.query(
        "SELECT api_key, webhook_token FROM server_instances ORDER BY id"
    )
    assert restored == [(api_key, token) for *_, api_key, token in SERVERS]
    assert deployment.query(routes_sql) == routes
    assert deployment.user_counts() == (1, 1)


def test_encrypted_files_and_backups_contain_no_plaintext(sqlite: Deployment):
    sqlite.alembic("upgrade", BEFORE_ENCRYPTION)
    sqlite.seed()
    assert leaked_secrets(sqlite.directory, "tellymeta.db*") == PLAINTEXT_SECRETS

    sqlite.alembic("upgrade", "head")
    sqlite.key = OLD_KEY
    sqlite.protect()
    jobs = sqlite3.connect(sqlite.directory / "tellymeta-jobs.db")
    jobs.execute("CREATE TABLE apscheduler_jobs (id TEXT)")
    jobs.close()
    assert sqlite.run("tests.deployment", "backup").stdout.split()[-1] == "ok"

    assert leaked_secrets(sqlite.directory, "tellymeta.db*") == []
    assert leaked_secrets(sqlite.directory, "backups/*") == []
    assert len(list(sqlite.directory.glob("backups/*-jobs.db"))) == 1


def test_reset_after_losing_master_key(sqlite: Deployment):
    sqlite.alembic("upgrade", BEFORE_ENCRYPTION)
    sqlite.seed()
    sqlite.alembic("upgrade", "head")
    sqlite.key = OLD_KEY
    sqlite.protect()
    before = sqlite.stored_secrets()
    assert "无需重置" in sqlite.run("scripts.reset_secrets", "--yes").stdout

    sqlite.key = NEW_KEY
    preview = sqlite.run("scripts.reset_secrets").stdout
    assert preview.count("  - ") == SECRET_COUNT
    assert sqlite.stored_secrets() == before, "未加 --yes 时只列出，不修改"

    sqlite.run("scripts.reset_secrets", "--yes")
    sqlite.protect()
    after = sqlite.read()
    assert [api_key for api_key, _ in after["servers"]] == ["", "", ""]
    assert not {token for _, token in after["servers"]} & set(PLAINTEXT_SECRETS)
    assert after["found_by_token"] == [1, 2, 3]
    assert (after["ai_key"], after["tmdb_key"]) == ("", "")
    assert after["ai_model"] == LOOKALIKE
    assert sqlite.user_counts() == (1, 1)


def test_copying_database_keeps_encryption(sqlite: Deployment, tmp_path: Path):
    sqlite.alembic("upgrade", BEFORE_ENCRYPTION)
    sqlite.seed()
    sqlite.alembic("upgrade", "head")
    sqlite.key = OLD_KEY
    sqlite.protect()
    target = Deployment(tmp_path / "target")
    target.directory.mkdir()

    sqlite.run(
        "scripts.migrate_db",
        *("--source", str(sqlite.directory / "tellymeta.db")),
        *("--target", str(target.directory / "tellymeta.db")),
    )

    target.key = OLD_KEY
    assert all(value.startswith("enc:v1:") for value in target.stored_secrets())
    assert target.read() == EXPECTED_READ
    assert target.user_counts() == (1, 1)

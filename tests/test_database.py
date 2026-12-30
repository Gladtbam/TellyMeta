"""数据库迁移与密钥加密。"""

import sqlite3
from pathlib import Path

import pytest

from tests.deployment import (
    BEFORE_ENCRYPTION,
    EXPECTED_READ,
    LOOKALIKE,
    NEW_KEY,
    OLD_KEY,
    PLAINTEXT_SECRETS,
    SERVERS,
    Deployment,
    leaked_secrets,
)

SECRET_COUNT = len(PLAINTEXT_SECRETS)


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

    encrypted = deployment.stored_secrets()
    deployment.key = ""
    deployment.alembic("downgrade", BEFORE_ENCRYPTION, check=False)
    assert deployment.stored_secrets() == encrypted, "没有主密钥时回退应中止"
    # SQLite 逐个提交迁移，中止时可能已回退较新的版本，重新升级即可恢复
    deployment.key = NEW_KEY
    deployment.alembic("upgrade", "head")
    assert deployment.read() == EXPECTED_READ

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
    sqlite.run("tests.deployment", "backup")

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

    arguments = (
        "scripts.migrate_db",
        *("--source", str(sqlite.directory / "tellymeta.db")),
        *("--target", str(target.directory / "tellymeta.db")),
    )
    sqlite.run(*arguments)

    target.key = OLD_KEY
    copied = target.stored_secrets()
    assert all(value.startswith("enc:v1:") for value in copied)
    assert target.read() == EXPECTED_READ
    assert target.user_counts() == (1, 1)

    refused = sqlite.run(*arguments, check=False)
    assert refused.returncode == 1
    assert "--truncate" in refused.stderr
    assert target.stored_secrets() == copied, "没有加 --truncate 时不能覆盖已有数据"


@pytest.mark.parametrize(
    ("driver", "database_url", "hint"),
    [
        ("aiosqlite", "", "在 .env 中填写 database_url"),
        ("asyncpg", "postgresql://u:secret@127.0.0.1:1/x", "uv sync --extra postgres"),
    ],
)
def test_missing_driver_is_explained(
    tmp_path: Path, driver: str, database_url: str, hint: str
):
    """镜像或安装方式与数据库不符时，说明该怎么改，而不是只抛出导入错误。"""
    deployment = Deployment(tmp_path, database_url)
    deployment.missing_drivers = [driver]
    refused = deployment.run("main", check=False)
    assert refused.returncode == 1
    assert "启动失败" in refused.stderr
    assert hint in refused.stderr
    assert "Traceback" not in refused.stderr
    assert "secret" not in refused.stderr

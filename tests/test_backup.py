"""数据库备份：内容完整、可恢复，失败时保留已有备份。"""

import os
import shutil
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import SQLAlchemyError

from core.table_copy import copy_all_tables, open_engine
from jobs import maintenance
from models.orm import Base, TelegramUser
from services import backup_service as backup
from tests.deployment import (
    BEFORE_ENCRYPTION,
    EXPECTED_READ,
    OLD_KEY,
    PLAINTEXT_SECRETS,
    Deployment,
    leaked_secrets,
)


def backups(directory: Path) -> list[Path]:
    """业务库备份文件，不含定时任务库。"""
    return [
        p
        for p in sorted(directory.glob("tellymeta_*.db"))
        if not p.stem.endswith("-jobs")
    ]


def restore_as_sqlite(source: Path, directory: Path) -> Deployment:
    """把备份直接当作 SQLite 数据库使用。"""
    directory.mkdir()
    shutil.copyfile(source, directory / "tellymeta.db")
    return Deployment(directory)


def test_backup_and_restore(
    deployment: Deployment, new_deployment: Callable[[], Deployment], tmp_path: Path
):
    deployment.alembic("upgrade", BEFORE_ENCRYPTION)
    deployment.seed()
    deployment.alembic("upgrade", "head")
    # 剧集服务器引用编号更大的下载器，恢复时被引用的行后写入
    deployment.query("UPDATE server_instances SET qb_server_id = 3 WHERE id = 2")
    deployment.key = OLD_KEY
    deployment.protect()

    output = deployment.run("scripts.backup_db").stdout
    [file] = backups(deployment.directory / "backups")
    assert str(file) in output
    assert leaked_secrets(deployment.directory, "backups/*") == []

    opened = restore_as_sqlite(file, tmp_path / "opened")
    opened.key = OLD_KEY
    assert "No new upgrade operations" in opened.alembic("check")
    assert opened.read() == EXPECTED_READ

    restored = new_deployment()
    restored.key = OLD_KEY
    target = restored.database_url or str(restored.directory / "tellymeta.db")
    args = ("scripts.migrate_db", "--source", str(file), "--target", target)
    for extra in ((), ("--truncate",)):
        restored.run(*args, *extra)
        assert restored.read() == EXPECTED_READ
        assert restored.user_counts() == (1, 1)
        linked = "SELECT id, qb_server_id FROM server_instances WHERE id = 2"
        assert restored.query(linked) == [(2, 3)]
    routes = "SELECT category, target_type FROM notification_routes ORDER BY 1, 2"
    assert restored.query(routes) == deployment.query(routes)
    created = restored.query(
        "INSERT INTO server_instances (name, server_type, url, api_key, webhook_token,"
        " webhook_token_hash,"
        " registration_mode, registration_count_limit, registration_time_limit)"
        " VALUES ('new', 'emby', 'http://x', '', 'x', 'h', 'default', 0, '0') RETURNING id"
    )
    assert created[0][0] > 3, "恢复后新增记录不能与已有编号冲突"


def test_restore_backup_from_older_version(
    sqlite: Deployment, new_deployment: Callable[[], Deployment]
):
    sqlite.alembic("upgrade", BEFORE_ENCRYPTION)
    sqlite.seed()
    source = sqlite.directory / "tellymeta.db"
    before = source.read_bytes()
    target = new_deployment()
    target.run(
        "scripts.migrate_db",
        *("--source", str(source)),
        *("--target", target.database_url or str(target.directory / "tellymeta.db")),
    )
    assert target.read() == EXPECTED_READ
    assert source.read_bytes() == before, "不能改动备份文件"


def test_extra_copy(deployment: Deployment, tmp_path: Path):
    deployment.alembic("upgrade", "head")
    copies = tmp_path / "other-disk"
    deployment.copy_dir = str(copies)

    failed = deployment.backup(check=False)
    assert failed.returncode == 1
    assert "可能是磁盘未挂载" in failed.stderr
    assert not copies.exists(), "目录不存在时不能自动创建"
    [local] = backups(deployment.directory / "backups")
    assert str(local) in failed.stderr, "本地备份仍然保留"

    copies.mkdir()
    deployment.backup()
    [copy] = backups(copies)
    assert copy.read_bytes() == (local.parent / copy.name).read_bytes()
    assert not list(copies.glob("*.partial"))


def test_unmounted_disk_is_reported(sqlite: Deployment, tmp_path: Path):
    """磁盘未挂载时，挂载点只是原磁盘上的空目录，不能当作备份成功。"""
    sqlite.alembic("upgrade", "head")
    mount_point = tmp_path / "other-disk"
    mount_point.mkdir()
    sqlite.copy_dir = str(mount_point)
    failed = sqlite.run("scripts.backup_db", check=False)
    assert failed.returncode == 1
    assert "同一块磁盘" in failed.stderr
    assert not list(mount_point.iterdir())
    assert len(backups(sqlite.directory / "backups")) == 1

    # 每日备份仍要清理数据目录中的旧备份，否则会占满数据库所在的磁盘
    expired = sqlite.directory / "backups" / "tellymeta_20200101.db"
    expired.touch()
    os.utime(expired, (0, 0))
    code = (
        "import asyncio, services.backup_service as b; asyncio.run(b.backup_database())"
    )
    assert "同一块磁盘" in sqlite.run_code(code).stderr
    assert not expired.exists()


def test_failed_backup_leaves_no_partial_files(sqlite: Deployment):
    """磁盘写满等情况下，半成品不能继续占用空间。"""
    sqlite.alembic("upgrade", "head")
    limit = 64 * 1024
    code = (
        "import resource, signal, runpy, sys;"
        "signal.signal(signal.SIGXFSZ, signal.SIG_IGN);"
        f"resource.setrlimit(resource.RLIMIT_FSIZE, ({limit}, {limit}));"
        "runpy.run_module('scripts.backup_db', run_name='__main__')"
    )
    failed = sqlite.run_code(code)
    assert failed.returncode == 1, failed.stderr
    assert "备份失败" in failed.stderr
    assert not list((sqlite.directory / "backups").iterdir())


def test_expired_backups_are_removed(sqlite: Deployment, tmp_path: Path):
    sqlite.alembic("upgrade", "head")
    copies = tmp_path / "other-disk"
    sqlite.copy_dir = str(copies)
    local = sqlite.directory / "backups"
    expired = [
        "tellymeta_20200101.db",
        "tellymeta_20200101-jobs.db",
        "tellymeta_20200101_101500.db",
        "tellymeta_20200101.db.partial",
        "tellymeta_20200101.db.partial-journal",
    ]
    unrelated = ["photos.db", "tellymeta_old.db", "tellymeta.db"]
    month_ago = time.time() - 30 * 86400
    for directory in (local, copies):
        directory.mkdir()
        for name in expired + unrelated:
            (directory / name).touch()
            os.utime(directory / name, (month_ago, month_ago))

    sqlite.backup()
    assert (local / expired[0]).exists(), "手动备份不清理旧备份"
    sqlite.run("tests.deployment", "backup")
    for directory in (local, copies):
        names = {path.name for path in directory.iterdir()}
        assert not names & set(expired)
        assert names >= set(unrelated), "只能清理本程序生成的备份"


def test_backup_includes_scheduled_jobs(sqlite: Deployment, tmp_path: Path):
    sqlite.alembic("upgrade", "head")
    sqlite.copy_dir = str(tmp_path)
    with closing(sqlite3.connect(sqlite.directory / "tellymeta-jobs.db")) as jobs:
        jobs.execute("CREATE TABLE apscheduler_jobs AS SELECT 'renew' AS id")
        jobs.commit()
    sqlite.backup()
    for directory in (sqlite.directory / "backups", tmp_path):
        [file] = directory.glob("tellymeta_*-jobs.db")
        with closing(sqlite3.connect(file)) as copy:
            assert copy.execute("SELECT id FROM apscheduler_jobs").fetchall() == [
                ("renew",)
            ]


def test_damaged_database_keeps_previous_backup(sqlite: Deployment):
    sqlite.alembic("upgrade", BEFORE_ENCRYPTION)
    sqlite.seed()
    sqlite.alembic("upgrade", "head")
    sqlite.run("tests.deployment", "backup")
    [file] = backups(sqlite.directory / "backups")
    good = file.read_bytes()

    database = sqlite.directory / "tellymeta.db"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (page,) = connection.execute(
            "SELECT rootpage FROM sqlite_master WHERE name = 'telegram_users'"
        ).fetchone()
        (size,) = connection.execute("PRAGMA page_size").fetchone()
    connection.close()
    with database.open("r+b") as stream:
        stream.seek((page - 1) * size)
        stream.write(b"\xff" * size)

    failed = sqlite.run("tests.deployment", "backup", check=False)
    assert failed.returncode == 1
    assert "已损坏" in failed.stderr
    assert file.read_bytes() == good


def test_copy_keeps_every_row(tmp_path: Path):
    """数据分批复制，超过一批时不能漏掉或重复。"""
    rows = [(number, number % 7) for number in range(1, 1204)]
    source, target = (
        open_engine(f"sqlite:///{tmp_path / name}.db") for name in ("source", "target")
    )
    with source.begin() as connection:
        Base.metadata.create_all(connection)
        users = [{"id": number, "score": score} for number, score in rows]
        connection.execute(insert(TelegramUser), users)
    with source.connect() as copied, target.begin() as connection:
        Base.metadata.create_all(connection)
        counts = copy_all_tables(copied, connection)
    assert counts["telegram_users"] == len(rows)
    with target.connect() as connection:
        saved = select(TelegramUser.id, TelegramUser.score).order_by(TelegramUser.id)
        assert [tuple(row) for row in connection.execute(saved)] == rows


def test_copy_errors_do_not_reveal_secrets():
    """备份失败的原因会写入日志并通知管理员，不能带出正在复制的内容。"""
    statement = text("INSERT INTO missing VALUES (:key)")
    with (
        open_engine("sqlite://").connect() as connection,
        pytest.raises(SQLAlchemyError) as error,
    ):
        connection.execute(statement, {"key": "s3"})
    assert "missing" in str(error.value)
    assert "s3" not in str(error.value)


def test_missing_database_is_reported(sqlite: Deployment):
    failed = sqlite.run("scripts.backup_db", check=False)
    assert failed.returncode == 1
    assert "备份失败" in failed.stderr
    assert not backups(sqlite.directory / "backups")


async def test_failure_sends_alert(monkeypatch: pytest.MonkeyPatch):
    alerts = []

    async def fail() -> None:
        raise backup.BackupError("disk full")

    async def capture(_app: object, payload: object, **_: object) -> bool:
        alerts.append(payload)
        return True

    monkeypatch.setattr(maintenance, "backup_database", fail)
    monkeypatch.setattr(maintenance, "emit_notification_safely", capture)
    await maintenance.auto_backup_db()
    [alert] = alerts
    assert alert.error_message == "disk full"


def test_plaintext_fixture_is_detectable(sqlite: Deployment):
    """确认上面的泄露检查确实能发现未加密的备份。"""
    sqlite.alembic("upgrade", BEFORE_ENCRYPTION)
    sqlite.seed()
    sqlite.alembic("upgrade", "head")
    sqlite.run("scripts.backup_db")
    assert leaked_secrets(sqlite.directory, "backups/*") == PLAINTEXT_SECRETS

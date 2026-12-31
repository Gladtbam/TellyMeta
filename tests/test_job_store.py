"""定时任务使用独立数据库，不与业务写入互相阻塞。"""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from core.job_store import create_scheduler
from tests.support import wait_until

finished: list[str] = []


def job(name: str) -> None:
    finished.append(name)


def after(seconds: float) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def _clear_finished() -> None:
    finished.clear()


async def test_existing_jobs_move_to_separate_database(tmp_path: Path):
    database = tmp_path / "app.db"
    legacy_store = SQLAlchemyJobStore(url=f"sqlite:///{database}")
    legacy = AsyncIOScheduler(jobstores={"default": legacy_store}, timezone="UTC")
    legacy.start()
    legacy.add_job(job, "date", run_date=after(999), args=["later"], id="later")
    legacy.shutdown()
    await asyncio.sleep(0)

    url = f"sqlite+aiosqlite:///{database}"
    for _ in range(2):
        scheduler = create_scheduler(url)
        scheduler.start(paused=True)
        assert [found.id for found in scheduler.get_jobs()] == ["later"]
        scheduler.shutdown()
    assert (tmp_path / "app-jobs.db").exists()


async def test_open_transaction_does_not_block_scheduler(tmp_path: Path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"
    engine = create_async_engine(url)
    scheduler = create_scheduler(url)
    scheduler.start()
    async with engine.begin() as connection:
        await connection.execute(text("CREATE TABLE sample (value INT)"))

    async with engine.begin() as connection:
        await connection.execute(text("INSERT INTO sample VALUES (1)"))
        started = time.monotonic()
        scheduler.add_job(job, "date", run_date=after(0.1), args=["during"], id="a")
        assert time.monotonic() - started < 3  # 被阻塞时要等到 5 秒的锁超时
        await wait_until(lambda: finished == ["during"])

    scheduler.shutdown()
    await engine.dispose()


async def test_scheduler_survives_store_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    scheduler = create_scheduler(f"sqlite+aiosqlite:///{tmp_path / 'app.db'}")
    scheduler.start()
    store = scheduler._jobstores["default"]
    remove_job = store.remove_job
    failures = iter([RuntimeError("database is gone")])

    def fail_once(job_id: str) -> None:
        for error in failures:
            raise error
        remove_job(job_id)

    monkeypatch.setattr(store, "remove_job", fail_once)
    scheduler.jobstore_retry_interval = 0.2
    for name, delay in (("first", 0.05), ("second", 0.4)):
        scheduler.add_job(
            job,
            "date",
            run_date=after(delay),
            args=[name],
            id=name,
            misfire_grace_time=None,
        )
    await wait_until(lambda: "second" in finished)
    scheduler.shutdown()


async def test_job_still_runs_after_a_short_stall(tmp_path: Path):
    """默认只容忍 1 秒延迟，事件循环短暂繁忙就会跳过当天的结算或备份。"""
    scheduler = create_scheduler(f"sqlite+aiosqlite:///{tmp_path / 'jobs.db'}")
    scheduler.start()
    late = after(-120)
    scheduler.add_job(job, "date", run_date=late, args=["late"], id="late")
    await wait_until(lambda: finished == ["late"])
    scheduler.shutdown()

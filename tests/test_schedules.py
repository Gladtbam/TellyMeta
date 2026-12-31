"""定时任务的执行时间：标准 crontab 语法、旧设置的沿用，以及保存后立即生效。"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx2
import pytest
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI

import bootstrap.lifespan
from core.crontab import CrontabError, build_crontab_trigger, normalize_crontab
from core.database import async_session
from core.job_store import create_scheduler
from core.time_utils import get_configured_timezone
from jobs.registry import SCHEDULER_JOBS_REGISTRY
from models.schemas import OpsConfigUpdateDto
from repositories import settings_schema as schema
from repositories.config_repo import ConfigRepository
from services.job_schedule import CRONTAB_JOBS
from tests.support import AppEnv, FakeTelegram, login

SHANGHAI = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 30, 12, 1, tzinfo=SHANGHAI)  # 周三
SCHEDULES = schema.SCHEDULES
OPS = "/api/settings/system/ops"
CRONTAB = "/api/settings/system/crontab"


def next_runs(expression: str, count: int = 3) -> list[str]:
    trigger = build_crontab_trigger(normalize_crontab(expression), SHANGHAI)
    runs: list[str] = []
    previous, now = None, NOW
    for _ in range(count):
        previous = trigger.get_next_fire_time(previous, now)
        assert previous is not None
        now = previous
        runs.append(f"{previous:%m-%d %H:%M}")
    return runs


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("0 4 * * *", ["12-31 04:00", "01-01 04:00", "01-02 04:00"]),
        ("*/20 * * * *", ["12-30 12:20", "12-30 12:40", "12-30 13:00"]),
        ("5,35 13-14 * * *", ["12-30 13:05", "12-30 13:35", "12-30 14:05"]),
        ("0 9-17/4 * * *", ["12-30 13:00", "12-30 17:00", "12-31 09:00"]),
        ("10/25 13 * * *", ["12-30 13:10", "12-30 13:35", "12-31 13:10"]),
        ("0 */24 * * *", ["12-31 00:00", "01-01 00:00", "01-02 00:00"]),
        # 星期以 0 和 7 表示周日，1 表示周一
        ("0 4 * * 0", ["01-03 04:00", "01-10 04:00", "01-17 04:00"]),
        ("0 4 * * 7", ["01-03 04:00", "01-10 04:00", "01-17 04:00"]),
        ("0 4 * * 1", ["01-04 04:00", "01-11 04:00", "01-18 04:00"]),
        ("0 4 * * MON-fri", ["12-31 04:00", "01-01 04:00", "01-04 04:00"]),
        ("0 4 * * sat-sun", ["01-02 04:00", "01-03 04:00", "01-09 04:00"]),
        ("0 4 * jan,MAR sun", ["01-03 04:00", "01-10 04:00", "01-17 04:00"]),
        # 日与周同时限定时，满足任意一个就执行
        ("0 0 13 * 5", ["01-01 00:00", "01-08 00:00", "01-13 00:00"]),
        ("0 0 30 2 1", ["02-01 00:00", "02-08 00:00", "02-15 00:00"]),
        # 以 * 开头的字段不算限定，两者都要满足
        ("0 0 */2 * 1", ["01-11 00:00", "01-25 00:00", "02-01 00:00"]),
        ("0 0 13 * */5", ["06-13 00:00", "08-13 00:00", "02-13 00:00"]),
        ("0 0 29 2 *", ["02-29 00:00"] * 3),
        ("0 0 31 * *", ["12-31 00:00", "01-31 00:00", "03-31 00:00"]),
        ("0 0 L * *", ["12-31 00:00", "01-31 00:00", "02-28 00:00"]),
        ("0 0 1,l * *", ["12-31 00:00", "01-01 00:00", "01-31 00:00"]),
        ("@hourly", ["12-30 13:00", "12-30 14:00", "12-30 15:00"]),
        ("@Daily", ["12-31 00:00", "01-01 00:00", "01-02 00:00"]),
        ("@weekly", ["01-03 00:00", "01-10 00:00", "01-17 00:00"]),
        ("@monthly", ["01-01 00:00", "02-01 00:00", "03-01 00:00"]),
        ("@yearly", ["01-01 00:00"] * 3),
    ],
)
def test_standard_crontab_syntax(expression: str, expected: list[str]):
    assert next_runs(expression) == expected


@pytest.mark.parametrize(
    ("expression", "reason"),
    [
        ("", "5 段"),
        ("0 4 * *", "现在是 4 段"),
        ("0 0 4 * * *", "现在是 6 段"),
        ("60 4 * * *", "「分」应在 0 到 59 之间"),
        ("0 24 * * *", "「时」应在 0 到 23 之间"),
        ("0 4 0 * *", "「日」应在 1 到 31 之间"),
        ("0 4 * 13 *", "「月」应在 1 到 12 之间"),
        ("0 4 * * 8", "「周」应在 0 到 7 之间"),
        ("*/0 * * * *", "间隔应在 1 到 60 之间"),
        ("*/90 * * * *", "间隔应在 1 到 60 之间"),
        ("1/2/3 * * * *", "间隔"),
        ("0 22-2 * * *", "请改为 22-23,0-2"),
        ("0 4 30 2 *", "永远不会执行"),
        ("0 4 31 4,6 *", "永远不会执行"),
        ("1,,2 * * * *", "「分」的写法有误"),
        ("1- * * * *", "「分」的写法有误"),
        ("0 4 * fri *", "「月」的写法有误"),
        ("٣ * * * *", "「分」的写法有误"),
        ("0 4 * * 5#2", "「周」的写法有误"),
        ("@reboot", "不支持 @reboot"),
    ],
)
def test_invalid_crontab_explains_why(expression: str, reason: str):
    with pytest.raises(CrontabError, match=reason):
        normalize_crontab(expression)


def test_text_typed_on_a_phone_is_accepted():
    assert normalize_crontab("  0\t4 １，１５　＊ ＊ ") == "0 4 1,15 * *"


def test_every_schedule_is_wired_up():
    """默认时间与任务登记处一致，且每一项都能保存。"""
    jobs = {job.kwargs["id"]: job.kwargs for job in SCHEDULER_JOBS_REGISTRY}
    assert set(CRONTAB_JOBS) == set(SCHEDULES) <= set(OpsConfigUpdateDto.model_fields)
    for name, expression in SCHEDULES.items():
        registered = jobs[CRONTAB_JOBS[name]]
        default = CronTrigger(
            hour=registered["hour"], minute=registered["minute"], timezone=SHANGHAI
        )
        trigger = build_crontab_trigger(expression, SHANGHAI)
        expected = default.get_next_fire_time(None, NOW)
        assert trigger.get_next_fire_time(None, NOW) == expected


async def save(values: dict[str, str]) -> None:
    async with async_session() as session:
        for key, value in values.items():
            await ConfigRepository(session).set_settings(key, value)


async def restart() -> None:
    """重新读取数据库中的设置，与程序启动时相同。"""
    async with async_session() as session:
        await ConfigRepository.load_all_to_cache(session)


async def read_schedule(api: httpx2.AsyncClient) -> str:
    response = await api.get("/api/settings/system", headers=login(1))
    return response.json()["schedule_backup_db"]


@pytest.mark.parametrize(
    ("day", "hhmm", "expected"),
    [
        ("*", "05:30", "30 5 * * *"),
        ("*/3", "00:05", "5 0 */3 * *"),
        ("1, 15", "23:00", "0 23 1,15 * *"),
        ("5/10", "04:00", "0 4 5/10 * *"),
        ("last", "04:00", "0 4 L * *"),
        ("99", "05:30", SCHEDULES["schedule_backup_db"]),
        ("*", "25:00", SCHEDULES["schedule_backup_db"]),
    ],
)
async def test_settings_from_older_versions_still_apply(
    api: httpx2.AsyncClient, day: str, hhmm: str, expected: str
):
    await save({"ops:schedule_backup_db_day": day, "ops:schedule_backup_db_time": hhmm})
    await restart()
    assert await read_schedule(api) == expected

    await save({"ops:schedule_backup_db": "0 */6 * * *"})
    await restart()
    assert await read_schedule(api) == "0 */6 * * *"


async def test_unreadable_schedule_falls_back(api: httpx2.AsyncClient):
    await save({"ops:schedule_backup_db": "每天"})
    assert await read_schedule(api) == SCHEDULES["schedule_backup_db"]


def next_run_times(scheduler: Any) -> dict[str, datetime]:
    return {
        job.id: job.next_run_time.astimezone(get_configured_timezone())
        for job in scheduler.get_jobs()
    }


async def test_saved_schedule_applies_immediately_and_after_restart(
    api: httpx2.AsyncClient,
    live_env: AppEnv,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    url = f"sqlite+aiosqlite:///{tmp_path / 'schedules.db'}"
    monkeypatch.setattr(bootstrap.lifespan, "DATABASE_URL", url)
    app = FastAPI()
    bootstrap.lifespan._start_scheduler(app)
    scheduler = app.state.scheduler
    try:
        assert next_run_times(scheduler)["auto_backup_db"].hour == 4
        live_env.app.state.scheduler = scheduler
        changed = {
            "schedule_backup_db": "7 5 L * *",
            "schedule_settle_scores": "9 6 13 * 5",
        }
        response = await api.post(OPS, json=SCHEDULES | changed, headers=login(1))
        assert response.status_code == 200, response.text
    finally:
        runs = next_run_times(scheduler)
        scheduler.shutdown()

    backup, settle = runs["auto_backup_db"], runs["settle_scores"]
    assert (backup.hour, backup.minute) == (5, 7)
    assert (backup + timedelta(days=1)).day == 1
    assert (settle.hour, settle.minute) == (6, 9)
    assert settle.day == 13 or settle.weekday() == 4

    await restart()
    app = FastAPI()
    bootstrap.lifespan._start_scheduler(app)
    try:
        restarted = next_run_times(app.state.scheduler)
        for job_id in CRONTAB_JOBS.values():
            assert restarted[job_id] == runs[job_id]
    finally:
        app.state.scheduler.shutdown()

    # 停机期间保存在任务库里的时间也能读回
    stored = create_scheduler(url)
    stored.start(paused=True)
    try:
        assert next_run_times(stored)["settle_scores"] == settle
    finally:
        stored.shutdown()


async def test_startup_uses_saved_schedules(
    live_env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    await save({"ops:schedule_cleanup_cache": "11 7 * * *"})
    monkeypatch.setattr(bootstrap.lifespan, "TelethonClientWarper", FakeTelegram)
    app = FastAPI()
    async with bootstrap.lifespan.lifespan(app):
        run = next_run_times(app.state.scheduler)["cleanup_api_cache"]
    assert (run.hour, run.minute) == (7, 11)


async def test_invalid_schedules_are_not_saved(api: httpx2.AsyncClient):
    body = SCHEDULES | {"schedule_cleanup_cache": "5 5 * * *"}
    broken = body | {"schedule_backup_db": "0 4 30 2 *"}
    response = await api.post(OPS, json=broken, headers=login(1))
    assert response.status_code == 400
    assert response.json()["message"].startswith("备份数据库：")

    # 更新前打开的旧页面不会提交这些字段，不能因此恢复成默认值
    for name in SCHEDULES:
        outdated = {key: value for key, value in body.items() if key != name}
        response = await api.post(OPS, json=outdated, headers=login(1))
        assert response.status_code == 422

    system = (await api.get("/api/settings/system", headers=login(1))).json()
    assert {name: system[name] for name in SCHEDULES} == SCHEDULES


async def test_preview(api: httpx2.AsyncClient):
    async def preview(expression: str, user_id: int = 1) -> httpx2.Response:
        params = {"expression": expression}
        return await api.get(CRONTAB, params=params, headers=login(user_id))

    response = await preview(" 30  4 * * ５ ")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["expression"] == "30 4 * * 5"
    assert result["timezone"] == str(get_configured_timezone())
    assert len(set(result["next_runs"])) == 5
    assert result["next_runs"] == sorted(result["next_runs"])
    for text in result["next_runs"]:
        date, weekday, clock = text.split()
        assert datetime.fromisoformat(date).weekday() == 4
        assert (weekday, clock) == ("周五", "04:30")

    response = await preview("0 4 * * 9")
    assert response.status_code == 400
    assert response.json()["message"] == "「周」应在 0 到 7 之间"
    assert (await preview("* " * 150)).status_code == 422
    assert (await preview("0 4 * * *", user_id=9)).status_code == 403

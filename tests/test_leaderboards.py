"""榜单：统计范围、名次、公开范围与每周播报。"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from sqlalchemy import NullPool, update
from sqlalchemy.ext.asyncio import create_async_engine

from core.config import get_settings
from core.database import async_session
from core.time_utils import to_utc
from jobs.community import post_watch_time_leaderboard
from jobs.registry import SCHEDULER_JOBS_REGISTRY
from models.orm import (
    GameAwardRecord,
    GameRound,
    MediaUser,
    MediaWatchDaily,
    ServerInstance,
    TelegramUser,
)
from repositories import leaderboard_repo as stats
from repositories.config_repo import ConfigRepository
from repositories.leaderboard_repo import LeaderboardRepository, Ranking
from services import leaderboard_service
from services.job_schedule import get_ops_schedule_overrides
from services.leaderboard_service import LeaderboardService
from services.notification_service import NotificationService
from tests.deployment import Deployment
from tests.support import AppEnv, login

ME, OTHER, THIRD = 9, 10, 11
# 周三：本周从 12-14 开始，本月从 12-01 开始
TODAY = date(2026, 12, 16)

Get = Callable[..., Awaitable[httpx2.Response]]


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch) -> date:
    monkeypatch.setattr(leaderboard_service, "local_today", lambda: TODAY)
    return TODAY


@pytest.fixture
def get(api: httpx2.AsyncClient) -> Get:
    async def request(board: str, period: str = "total", user_id: int = ME) -> Any:
        return await api.get(
            f"/api/miniapp/leaderboards/{board}",
            params={"period": period},
            headers=login(user_id),
        )

    return request


async def save(*rows: Any) -> None:
    async with async_session() as session:
        session.add_all(rows)
        await session.commit()


async def set_config(key: str, value: str) -> None:
    async with async_session() as session:
        await ConfigRepository(session).set_settings(key, value)


async def share_watch_time() -> None:
    await set_config(ConfigRepository.KEY_ENABLE_WATCH_TIME_LEADERBOARD, "true")


async def add_user(user_id: int, **fields: Any) -> None:
    await save(TelegramUser(id=user_id, **fields))


async def add_watch_time(
    user_id: int, server_id: int, days: dict[date, int], *, total: int = 0
) -> None:
    await save(
        MediaUser(
            id=user_id,
            server_id=server_id,
            media_id=f"{user_id}-{server_id}",
            media_name=f"user{user_id}",
            expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            total_watch_time_seconds=total,
        )
    )
    await save(
        *(
            MediaWatchDaily(
                user_id=user_id,
                server_id=server_id,
                watch_date=day,
                watch_seconds=seconds,
                updated_at=datetime.now(UTC),
            )
            for day, seconds in days.items()
        )
    )


def standings(response: httpx2.Response) -> list[tuple[int, int, bool]]:
    assert response.status_code == 200, response.text
    return [
        (entry["rank"], entry["value"], entry["is_me"])
        for entry in response.json()["entries"]
    ]


async def test_points_ranking_shares_rank_on_ties(env: AppEnv, get: Get):
    for user_id, score in ((ME, 50), (OTHER, 80), (THIRD, 50), (12, 10), (13, 0)):
        await add_user(user_id, score=score)
    response = await get("points")
    assert standings(response) == [
        (1, 80, False),
        (2, 50, True),
        (2, 50, False),
        (4, 10, False),
    ]
    body = response.json()
    assert (body["my_rank"], body["my_value"], body["participant_count"]) == (2, 50, 4)


async def test_own_rank_is_shown_outside_the_list(env: AppEnv, get: Get):
    await save(*(TelegramUser(id=100 + i, score=1000 - i) for i in range(30)))
    await add_user(ME, score=5)
    body = (await get("points")).json()
    assert len(body["entries"]) == 20
    assert not any(entry["is_me"] for entry in body["entries"])
    assert (body["my_rank"], body["my_value"], body["participant_count"]) == (31, 5, 31)

    body = (await get("points", user_id=12)).json()
    assert (body["my_rank"], body["my_value"]) == (None, 0)


async def test_watch_time_sums_servers_within_period(
    env: AppEnv, get: Get, today: date
):
    await share_watch_time()
    first, second = (
        await env.add_server(name="first"),
        await env.add_server(name="second"),
    )
    for user_id in (ME, OTHER):
        await add_user(user_id)
    monday = date(2026, 12, 14)
    await add_watch_time(ME, first, {today: 100, monday: 20}, total=1000)
    await add_watch_time(ME, second, {today: 30}, total=500)
    await add_watch_time(
        OTHER,
        first,
        {
            monday: 140,
            monday - timedelta(days=1): 5000,
            date(2026, 11, 30): 9000,
        },
        total=20000,
    )

    week = await get("watch_time", "week")
    assert standings(week) == [(1, 150, True), (2, 140, False)]
    assert week.json()["start_date"] == "2026-12-14"
    month = await get("watch_time", "month")
    assert standings(month) == [(1, 5140, False), (2, 150, True)]
    assert month.json()["start_date"] == "2026-12-01"
    assert standings(await get("watch_time")) == [(1, 20000, False), (2, 1500, True)]


async def test_checkin_streak_excludes_broken_streaks(
    env: AppEnv, get: Get, today: date
):
    midnight = to_utc(datetime.combine(today, datetime.min.time()))
    yesterday = midnight - timedelta(days=1)
    for user_id, last, streak, total in (
        (ME, yesterday, 3, 40),
        (OTHER, yesterday - timedelta(seconds=1), 99, 99),
        (THIRD, midnight, 7, 7),
    ):
        await add_user(
            user_id,
            last_checkin=last,
            consecutive_checkin_count=streak,
            checkin_count=total,
        )
    assert standings(await get("checkin", "streak")) == [(1, 7, False), (2, 3, True)]
    assert standings(await get("checkin")) == [
        (1, 99, False),
        (2, 40, True),
        (3, 7, False),
    ]


async def test_game_awards_are_counted_by_local_week(
    env: AppEnv, get: Get, today: date
):
    await set_config(ConfigRepository.KEY_ENABLE_CHAT_DROP_GAMES, "true")
    for user_id in (ME, OTHER):
        await add_user(user_id)
    monday = to_utc(datetime(2026, 12, 14))
    game = GameRound(
        game_type="chest",
        chat_id=-1,
        status="settled",
        started_at=monday,
        expires_at=monday,
    )
    await save(game)
    await save(
        *(
            GameAwardRecord(
                round_id=game.id,
                user_id=user_id,
                reward_category="points",
                reward_summary="",
                created_at=created_at,
            )
            for user_id, created_at in (
                (ME, monday),
                (OTHER, monday - timedelta(seconds=1)),
                (OTHER, monday - timedelta(days=2)),
            )
        )
    )
    assert standings(await get("games", "week")) == [(1, 1, True)]
    assert standings(await get("games", "month")) == [(1, 2, False), (2, 1, True)]


async def test_boards_follow_feature_switches(
    env: AppEnv, get: Get, api: httpx2.AsyncClient
):
    async def boards() -> list[str]:
        response = await api.get("/api/miniapp/me", headers=login(ME))
        assert response.status_code == 200, response.text
        return response.json()["leaderboards"]

    await add_user(ME)
    assert await boards() == ["points", "checkin"], "观看时长默认不公开"
    assert (await get("watch_time")).status_code == 404

    await share_watch_time()
    assert await boards() == ["points", "watch_time", "checkin"]
    await set_config(ConfigRepository.KEY_ENABLE_WATCH_TIME, "false")
    assert (await get("watch_time")).status_code == 404
    await set_config(ConfigRepository.KEY_ENABLE_POINTS, "false")
    assert await boards() == []
    await set_config(ConfigRepository.KEY_ENABLE_POINTS, "true")
    await set_config(ConfigRepository.KEY_ENABLE_LEADERBOARDS, "false")
    assert await boards() == []
    assert (await get("points")).status_code == 404


async def test_boards_are_for_group_members_only(
    env: AppEnv, get: Get, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    await add_user(ME)
    assert (await get("points", "week")).status_code == 400
    assert (await get("unknown")).status_code == 422
    assert (await api.get("/api/miniapp/leaderboards/points")).status_code == 401

    monkeypatch.setattr(
        env.telegram, "get_participant", AsyncMock(return_value=None), raising=False
    )
    assert (await get("points")).status_code == 403
    me = await api.get("/api/miniapp/me", headers=login(ME))
    assert me.json()["leaderboards"] == []


async def test_names_are_cached(env: AppEnv, get: Get, monkeypatch: pytest.MonkeyPatch):
    lookup = AsyncMock(side_effect=lambda uid, **_: "阿明" if uid == ME else None)
    monkeypatch.setattr(env.telegram, "get_user_name", lookup, raising=False)
    for user_id, score in ((ME, 2), (OTHER, 1)):
        await add_user(user_id, score=score)
    for _ in range(2):
        body = (await get("points")).json()
        assert [entry["name"] for entry in body["entries"]] == ["阿明", f"ID {OTHER}"]
    looked_up = [call.args[0] for call in lookup.await_args_list]
    assert looked_up.count(ME) == 1
    assert looked_up.count(OTHER) == 2, "查询失败时不缓存，下次重试"


async def test_slow_name_lookup_does_not_lose_other_names(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    async def lookup(user_id: int, **_: Any) -> str:
        await asyncio.sleep(60 if user_id == OTHER else 0)
        return f"用户{user_id}"

    monkeypatch.setattr(env.telegram, "get_user_name", lookup, raising=False)
    monkeypatch.setattr("services.notification_service._NAME_LOOKUP_SECONDS", 0.05)
    for user_id, score in ((ME, 2), (OTHER, 1)):
        await add_user(user_id, score=score)
    async with async_session() as session:
        board = await LeaderboardService(env.app, session).get_board(
            "points", "total", ME
        )
    assert board is not None
    assert [entry.name for entry in board.entries] == [f"用户{ME}", f"ID {OTHER}"]


async def test_weekly_report_covers_last_seven_days(
    live_env: AppEnv, api: httpx2.AsyncClient, today: date
):
    async def run() -> list[dict[str, Any]]:
        """执行每周任务，返回发到群里的消息。"""
        live_env.telegram.calls.clear()
        await post_watch_time_leaderboard()
        await NotificationService(live_env.app).runtime.drain(10)
        return [
            kwargs
            for name, _, kwargs in live_env.telegram.calls
            if name == "send_message"
        ]

    server_id = await live_env.add_server(name="media")
    for user_id in (ME, OTHER):
        await add_user(user_id)
    yesterday = today - timedelta(days=1)
    await add_watch_time(
        ME,
        server_id,
        {today: 90000, yesterday: 3600, yesterday - timedelta(days=6): 60},
    )
    await add_watch_time(OTHER, server_id, {yesterday - timedelta(days=7): 7200})

    assert await run() == [], "默认不公布观看时长"
    await share_watch_time()
    [sent] = await run()
    assert sent["chat_id"] == get_settings().telegram_chat_id
    assert "12-09 至 12-15" in sent["message"]
    assert "1 小时 1 分钟" in sent["message"]
    assert "共 <b>1</b> 人上榜" in sent["message"]
    assert sent["buttons"][0][0].type.url.endswith("?startapp=leaderboard_watch_time")

    await set_config(ConfigRepository.KEY_ENABLE_LEADERBOARDS, "false")
    [sent] = await run()
    assert not sent["buttons"], "榜单页关闭时不附带入口"

    route = {
        "scope_type": "global",
        "category": "community_watch_time",
        "target_type": "disabled",
    }
    response = await api.put(
        "/api/settings/notification_routes", json=route, headers=login(1)
    )
    assert response.status_code == 200, response.text
    assert await run() == [], "可以只保留小程序榜单，不发到群里"

    route["target_type"] = "main_chat"
    await api.put("/api/settings/notification_routes", json=route, headers=login(1))
    async with async_session() as session:
        await session.execute(update(MediaWatchDaily).values(watch_seconds=0))
        await session.commit()
    assert await run() == [], "没有数据时不发送空榜单"


async def test_schedule_is_configurable(env: AppEnv, api: httpx2.AsyncClient):
    assert get_ops_schedule_overrides()["post_watch_time_leaderboard"] == (
        "cron",
        {"day_of_week": 0, "hour": 10, "minute": 0},
    )
    url = "/api/settings/system/leaderboards"
    body = {
        "schedule_watch_time_leaderboard_weekday": 6,
        "schedule_watch_time_leaderboard_time": "20:30",
    }
    assert (await api.post(url, json=body, headers=login(ME))).status_code == 403
    response = await api.post(url, json=body, headers=login(1))
    assert response.status_code == 200, response.text
    assert get_ops_schedule_overrides()["post_watch_time_leaderboard"] == (
        "cron",
        {"day_of_week": 6, "hour": 20, "minute": 30},
    )
    for invalid in (
        {"schedule_watch_time_leaderboard_weekday": 7},
        {"schedule_watch_time_leaderboard_time": "25:00"},
    ):
        response = await api.post(url, json=body | invalid, headers=login(1))
        assert response.status_code in (400, 422)

    async def shared() -> bool:
        system = await api.get("/api/settings/system", headers=login(1))
        return system.json()["enable_watch_time_leaderboard"]

    assert await shared() is False
    toggled = await api.post(
        "/api/settings/system/enable_watch_time_leaderboard/toggle", headers=login(1)
    )
    assert toggled.status_code == 200, toggled.text
    assert await shared() is True


async def test_queries_on_every_database(deployment: Deployment):
    deployment.alembic("upgrade", "head")
    url = deployment.database_url or (
        f"sqlite+aiosqlite:///{deployment.directory / 'tellymeta.db'}"
    )
    now = datetime.now(UTC)
    engine = create_async_engine(url, poolclass=NullPool)
    async_session.configure(bind=engine)
    try:
        await save(
            ServerInstance(id=1, name="media", server_type="emby", webhook_token="t"),
            TelegramUser(
                id=ME,
                score=3,
                checkin_count=4,
                consecutive_checkin_count=2,
                last_checkin=now,
            ),
        )
        await add_watch_time(ME, 1, {TODAY: 60}, total=2**40)
        game = GameRound(
            game_type="chest", chat_id=-1, status="settled", expires_at=now
        )
        await save(game)
        await save(
            GameAwardRecord(
                round_id=game.id,
                user_id=ME,
                reward_category="points",
                reward_summary="",
            )
        )
        async with async_session() as session:
            repo = LeaderboardRepository(session)
            for totals, value in (
                (stats.points(), 3),
                (stats.checkin_total(), 4),
                (stats.checkin_streak(now - timedelta(days=1)), 2),
                (stats.watch_time_total(), 2**40),
                (stats.watch_time_between(TODAY, TODAY), 60),
                (stats.game_awards(), 1),
                (stats.game_awards(now - timedelta(days=1)), 1),
            ):
                assert await repo.top(totals, 5) == ([Ranking(ME, value, 1)], 1)
                assert await repo.find(totals, ME) == Ranking(ME, value, 1)
                assert await repo.find(totals, OTHER) is None
    finally:
        await engine.dispose()


def test_job_is_registered():
    jobs = {job.kwargs["id"]: job for job in SCHEDULER_JOBS_REGISTRY}
    assert set(get_ops_schedule_overrides()) <= set(jobs)

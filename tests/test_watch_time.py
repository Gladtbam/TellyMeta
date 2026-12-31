"""播放时长：跨日入账、陈旧会话处理与相关查询。"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from core.database import async_session
from core.time_utils import get_configured_timezone
from models.orm import MediaPlaybackSession, MediaWatchDaily, ServerInstance
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from repositories.watch_time_repo import WatchTimeRepository
from services.watch_time.events import NormalizedPlaybackEvent, PlaybackAction
from services.watch_time_service import WatchTimeService
from tests.support import AppEnv

TICKS = 10_000_000


async def play(
    server_id: int, now: datetime, position: int, **fields: Any
) -> int | None:
    """上报一次播放事件，返回新增计入的秒数。"""
    defaults: dict[str, Any] = {
        "action": PlaybackAction.PROGRESS,
        "media_user_id": "m1",
        "item_id": "film",
        "session_key": "tv",
        "position_ticks": position * TICKS,
    }
    event = NormalizedPlaybackEvent(**(defaults | fields))
    async with async_session() as session:
        server = await session.get(ServerInstance, server_id)
        assert server is not None
        return await WatchTimeService(
            session, clock=lambda: now
        ).process_playback_event(server, event, commit=True)


async def rows(model: Any) -> list[Any]:
    async with async_session() as session:
        return list((await session.scalars(select(model).order_by(model.id))).all())


@pytest.fixture
async def server(env: AppEnv) -> int:
    server_id = await env.add_server(server_type="jellyfin", enable_watch_time=True)
    await env.add_account(1, server_id, "m1")
    return server_id


async def test_watching_past_midnight_counts_for_both_days(env: AppEnv, server: int):
    midnight = datetime(2026, 12, 21, tzinfo=get_configured_timezone())
    start = midnight.astimezone(UTC) - timedelta(seconds=60)
    await play(server, start, 0, action=PlaybackAction.START)
    for step in range(1, 7):
        await play(server, start + timedelta(seconds=30 * step), 30 * step)
    # 同一时间在另一台设备上播放，不重复计时
    await play(server, start, 0, action=PlaybackAction.START, session_key="phone")
    again = await play(server, start + timedelta(seconds=30), 30, session_key="phone")

    assert again == 0
    daily = {
        row.watch_date.day: row.watch_seconds for row in await rows(MediaWatchDaily)
    }
    assert daily == {20: 60, 21: 120}
    account = await env.find_account(1, server)
    assert account is not None
    assert account.cycle_watch_time_seconds == 180


async def test_new_playback_closes_stale_sessions_except_paused(server: int):
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    await play(server, now, 0, action=PlaybackAction.START, session_key="playing")
    await play(server, now, 0, action=PlaybackAction.START, session_key="paused")
    await play(
        server,
        now + timedelta(seconds=10),
        10,
        action=PlaybackAction.PAUSE,
        session_key="paused",
        is_paused=True,
    )
    later = now + timedelta(hours=2)
    await play(server, later, 0, action=PlaybackAction.START, session_key="new")

    active = {s.session_key: s.is_active for s in await rows(MediaPlaybackSession)}
    assert active == {"playing": False, "paused": True, "new": True}


async def test_reads_see_what_other_requests_committed(env: AppEnv, server: int):
    """等待账号锁期间账号可能已被改动，用旧数据计算会覆盖别人的结果。"""
    async with async_session() as session:
        repo = WatchTimeRepository(session)
        before = await repo.reload_media_user(1, server)
        assert before is not None
        await session.commit()
        await env.update_account(1, server, cycle_watch_time_seconds=77)
        assert before.cycle_watch_time_seconds == 0
        after = await repo.reload_media_user(1, server)
        assert after is not None
        assert after.cycle_watch_time_seconds == 77


async def test_heartbeat_covers_only_metered_emby_servers(env: AppEnv):
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    kinds: dict[str, dict[str, Any]] = {
        "ok": {},
        "idle": {},
        "off": {"is_enabled": False},
        "unmetered": {"enable_watch_time": False},
        "jellyfin": {"server_type": "jellyfin"},
    }
    ids = {
        name: await env.add_server(name=name, **{"enable_watch_time": True, **fields})
        for name, fields in kinds.items()
    }
    for name, server_id in ids.items():
        await env.add_account(1, server_id, name)
    async with async_session() as session:
        session.add_all(
            MediaPlaybackSession(
                user_id=1,
                server_id=server_id,
                session_key="tv",
                item_id="film",
                is_active=True,
                last_event_at=now,
                last_effective_at=now,
            )
            for name, server_id in ids.items()
            if name != "idle"
        )
        await session.commit()
        repo = WatchTimeRepository(session)
        assert [s.name for s in await repo.list_heartbeat_servers()] == ["ok"]
        others = set(await repo.list_unheartbeatable_server_ids())
        assert others == {ids[name] for name in ("off", "unmetered", "jellyfin")}


async def test_traffic_lookups_use_enabled_media_servers_only(env: AppEnv):
    media_id = "0123456789abcdef0123456789abcdef"
    emby = await env.add_server(name="emby")
    jellyfin = await env.add_server(name="jellyfin", server_type="jellyfin")
    await env.add_server(name="off", is_enabled=False)
    await env.add_server(name="sonarr", server_type="sonarr")
    await env.add_account(1, emby, media_id)

    async with async_session() as session:
        servers = await ServerRepository(session).get_enabled_media_servers()
        assert {s.id for s in servers} == {emby, jellyfin}
        find = MediaRepository(session).find_user_id
        assert await find(emby, media_id) == 1
        assert await find(emby, "01234567-89ab-cdef-0123-456789abcdef") == 1
        assert await find(jellyfin, media_id) is None


@pytest.mark.parametrize(
    ("action", "delay", "fields", "active"),
    [
        (PlaybackAction.PROGRESS, 0.1, {}, False),
        (PlaybackAction.UNPAUSE, 0.1, {}, False),
        # 换了影片、换了一次播放，或过了一段时间的，才是重新开始
        (PlaybackAction.PROGRESS, 0.1, {"item_id": "another"}, True),
        (PlaybackAction.PROGRESS, 0.1, {"play_session_id": "second"}, True),
        (PlaybackAction.PROGRESS, 40, {}, True),
    ],
)
async def test_report_arriving_after_stop(
    server: int,
    action: PlaybackAction,
    delay: float,
    fields: dict[str, Any],
    active: bool,
):
    start = datetime(2026, 12, 20, 12, tzinfo=UTC)
    first = {"play_session_id": "first"}
    await play(server, start, 0, action=PlaybackAction.START, **first)
    end = start + timedelta(seconds=20)
    await play(server, end, 20, action=PlaybackAction.STOP, **first)
    late = end + timedelta(seconds=delay)
    await play(server, late, 20, action=action, **(first | fields))
    [session] = await rows(MediaPlaybackSession)
    assert session.is_active is active

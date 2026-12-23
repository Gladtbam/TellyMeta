"""积分明细：每次变动都有记录，且始终与余额一致。"""

import asyncio
from datetime import timedelta
from itertools import pairwise
from typing import Any

import httpx2
import pytest
from sqlalchemy import NullPool, select
from sqlalchemy.ext.asyncio import create_async_engine

from core.database import async_session
from core.scheduler_jobs import SCORE_RECORD_RETENTION, cleanup_score_records
from core.time_utils import utc_now
from models.orm import ScoreReason, ScoreRecord, TelegramUser
from repositories.config_repo import ConfigRepository
from repositories.score_repo import ScoreRepository
from repositories.telegram_repo import TelegramRepository
from services.reward_service import CommunityRewardService
from services.user_service import UserService
from tests.deployment import Deployment
from tests.support import GIB, AppEnv, login

ME, OTHER = 9, 10


async def get_records(user_id: int = ME) -> list[tuple[str, int, int, str]]:
    """按发生顺序返回明细，并确认余额前后衔接、与账户一致。"""
    async with async_session() as session:
        rows = await session.scalars(
            select(ScoreRecord)
            .where(ScoreRecord.user_id == user_id)
            .order_by(ScoreRecord.id)
        )
        records = [(r.reason, r.delta, r.balance, r.detail) for r in rows]
        user = await session.get(TelegramUser, user_id)
    assert user is not None
    for previous, current in pairwise(records):
        assert previous[2] + current[1] == current[2]
    if records:
        assert records[-1][2] == user.score
    return records


async def change(method: str, *args: Any, **kwargs: Any) -> Any:
    async with async_session() as session:
        return await getattr(TelegramRepository(session), method)(*args, **kwargs)


async def test_balance_never_goes_below_zero(env: AppEnv):
    await env.add_user(ME, score=30)
    await change("update_score", ME, -50, reason=ScoreReason.ADMIN, detail="admin")
    assert await get_records() == [("admin", -30, 0, "admin")], "只记录实际扣掉的积分"
    await change("update_score", ME, -5, reason=ScoreReason.ADMIN)
    assert len(await get_records()) == 1, "余额没有变化时不记录"

    cost = {"reason": ScoreReason.RENEW, "detail": "media"}
    assert not await change("deduct_score_if_sufficient", ME, 1, **cost)
    assert len(await get_records()) == 1, "积分不足时不记录"


async def test_everyday_changes_are_recorded(env: AppEnv, api: httpx2.AsyncClient):
    await env.add_user(1, is_admin=True)
    await env.add_user(ME, score=100)
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_POINTS_CHECKIN] = "true"
    async with async_session() as session:
        result = await UserService(env.app, session).perform_checkin(ME, "me")
        assert result.success, result.message
        await CommunityRewardService(env.app, session).grant_points(ME, 7, label="数独")
    await change("batch_update_scores", {ME: 3, OTHER: 4}, reason=ScoreReason.CHAT)

    response = await api.post(
        f"/api/miniapp/admin/user/{ME}/change_score",
        json={"score_change": -20},
        headers=login(1),
    )
    assert response.status_code == 200, response.text
    response = await api.post(f"/api/miniapp/admin/user/{ME}/warn", headers=login(1))
    assert response.status_code == 200, response.text

    records = await get_records()
    assert [reason for reason, *_ in records] == [
        "checkin",
        "game",
        "chat",
        "admin",
        "warning",
    ]
    deltas = {reason: delta for reason, delta, *_ in records}
    assert deltas["checkin"] > 0
    assert (deltas["game"], deltas["chat"], deltas["admin"]) == (7, 3, -20)
    assert deltas["warning"] < 0
    assert await get_records(OTHER) == [("chat", 4, 4, "")], "首次发言的用户也有记录"


@pytest.mark.parametrize("server_down", [False, True])
async def test_purchases_and_refunds_are_recorded(env: AppEnv, server_down: bool):
    server_id, media = await env.add_media_server(
        "emby",
        name="影院",
        enable_traffic=True,
        enable_traffic_auto_suspend=True,
        traffic_quota_bytes=GIB,
        allow_traffic_pack=True,
        traffic_pack_points_mode="fixed",
        traffic_pack_points_fixed=30,
    )
    await env.add_user(ME, score=100)
    await env.add_account(
        ME,
        server_id,
        media.add_user("me", disabled=True),
        is_traffic_suspended=True,
        cycle_traffic_bytes=GIB,
    )
    media.down = server_down
    result = await env.account_call("redeem_traffic_pack", ME, server_id, 1)
    assert result.success is not server_down, result.message
    charge = ("traffic_pack", -30, 70, "影院")
    refund = ("traffic_pack", 30, 100, "影院")
    assert await get_records() == ([charge, refund] if server_down else [charge])


async def test_concurrent_changes_stay_consistent(env: AppEnv):
    await env.add_user(ME, score=50)
    cost = {"reason": ScoreReason.RENEW}
    results = await asyncio.gather(
        *(change("deduct_score_if_sufficient", ME, 10, **cost) for _ in range(8)),
        *(change("update_score", ME, 1, reason=ScoreReason.CHAT) for _ in range(5)),
    )
    assert sum(result is True for result in results[:8]) == 5
    records = await get_records()
    assert len(records) == 10
    assert records[-1][2] == 5


async def test_pages_and_permissions(env: AppEnv, api: httpx2.AsyncClient):
    await env.add_user(1, is_admin=True)
    await env.add_user(ME, OTHER)
    async with async_session() as session:
        scores = ScoreRepository(session)
        for _ in range(35):
            await scores.change(ME, 1, reason=ScoreReason.CHAT)
        await scores.change(OTHER, 1000, reason=ScoreReason.ADMIN)
        await session.commit()

    async def fetch(url: str, user_id: int, before: int | None = None) -> Any:
        params = {} if before is None else {"before_id": before}
        response = await api.get(url, params=params, headers=login(user_id))
        return response.json() if response.status_code == 200 else response.status_code

    own = "/api/miniapp/score_records"
    first = await fetch(own, ME)
    assert [item["balance"] for item in first["items"]] == list(range(35, 5, -1))
    assert first["has_more"]
    second = await fetch(own, ME, first["items"][-1]["id"])
    assert [item["balance"] for item in second["items"]] == list(range(5, 0, -1))
    assert not second["has_more"]

    admin_url = f"/api/miniapp/admin/user/{ME}/score_records"
    assert await fetch(admin_url, 1) == first
    assert await fetch(admin_url, OTHER) == 403
    assert await fetch(own, ME, 0) == 422


async def test_old_records_are_removed(env: AppEnv, monkeypatch: pytest.MonkeyPatch):
    await env.add_user(ME)
    old = utc_now() - SCORE_RECORD_RETENTION - timedelta(hours=1)
    async with async_session() as session:
        for detail, created_at in {"old": old, "new": utc_now()}.items():
            session.add(
                ScoreRecord(
                    user_id=ME,
                    delta=1,
                    balance=1,
                    reason="chat",
                    detail=detail,
                    created_at=created_at,
                )
            )
        await session.commit()
    await cleanup_score_records()
    async with async_session() as session:
        assert (await session.scalars(select(ScoreRecord.detail))).all() == ["new"]


async def test_ledger_on_every_database(deployment: Deployment):
    """两种数据库的行锁机制不同，各自验证并发时明细与余额一致。"""
    deployment.alembic("upgrade", "head")
    url = deployment.database_url or (
        f"sqlite+aiosqlite:///{deployment.directory / 'tellymeta.db'}"
    )
    engine = create_async_engine(url, poolclass=NullPool)
    async_session.configure(bind=engine)
    try:
        async with async_session() as session:
            session.add(TelegramUser(id=ME, score=50))
            await session.commit()
        cost = {"reason": ScoreReason.RENEW}
        spend = [change("deduct_score_if_sufficient", ME, 10, **cost) for _ in range(8)]
        gain = [
            change("update_score", ME, 1, reason=ScoreReason.CHAT) for _ in range(4)
        ]
        batch = [
            change("batch_update_scores", {ME: 1, OTHER: 1}, reason=ScoreReason.CHAT)
        ]
        results = await asyncio.gather(*spend, *gain, *batch)
        assert sum(result is True for result in results[:8]) == 5
        assert (await get_records())[-1][2] == 5
        assert await get_records(OTHER) == [("chat", 1, 1, "")]
    finally:
        await engine.dispose()

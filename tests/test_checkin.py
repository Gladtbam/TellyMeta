"""签到积分：区间可以含负数，抽到时扣分。"""

from datetime import timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import select

from core.database import async_session
from core.economy_policy import (
    LUCKY_REWARD_SPECS,
    LuckyRewardCategory,
    calculate_lucky_points_reward,
)
from core.time_utils import utc_now
from models.orm import ScoreRecord, TelegramUser
from services.user_service import UserService
from tests.support import AppEnv, login

ME = 9


class Checkin:
    """管理员保存签到设置后，由用户签到。"""

    def __init__(self, env: AppEnv, api: httpx2.AsyncClient) -> None:
        self.env = env
        self.api = api

    async def configure(self, low: int, high: int, **others: int) -> dict[str, Any]:
        fields = {"checkin_min": low, "checkin_max": high, **others}
        response = await self.api.post(
            "/api/settings/system/points",
            json={f"points_{name}": value for name, value in fields.items()},
            headers=login(1),
        )
        saved = response.json()
        assert saved["success"] is (response.status_code == 200), response.text
        return saved

    async def perform(self) -> tuple[str, int, list[tuple[str, int]]]:
        """返回回复内容、签到后的余额和积分明细。"""
        async with async_session() as session:
            result = await UserService(self.env.app, session).perform_checkin(ME, "me")
            assert result.success, result.message
        async with async_session() as session:
            user = await session.get(TelegramUser, ME)
            records = await session.scalars(select(ScoreRecord))
            assert user is not None
            return result.message, user.score, [(r.reason, r.delta) for r in records]


@pytest.fixture
async def checkin(env: AppEnv, api: httpx2.AsyncClient) -> Checkin:
    await env.add_user(1, is_admin=True)
    return Checkin(env, api)


async def test_negative_range_is_saved_and_shown(
    checkin: Checkin, api: httpx2.AsyncClient
):
    assert (await checkin.configure(-5, 3))["success"]
    response = await api.get("/api/settings/system", headers=login(1))
    saved = response.json()
    assert (saved["points_checkin_min"], saved["points_checkin_max"]) == (-5, 3)

    rejected = await checkin.configure(-1, -5)
    assert not rejected["success"] and "不能小于最小值" in rejected["message"]
    assert not (await checkin.configure(1, 3, checkin_consecutive_bonus=-1))["success"]


@pytest.mark.parametrize(
    ("score", "balance", "records"),
    [
        pytest.param(30, 26, [("checkin", -4)], id="enough"),
        pytest.param(3, 0, [("checkin", -3)], id="partly"),
        pytest.param(0, 0, [], id="empty"),
    ],
)
async def test_negative_draw_deducts_down_to_zero(
    checkin: Checkin, score: int, balance: int, records: list[tuple[str, int]]
):
    await checkin.env.add_user(ME, score=score)
    await checkin.configure(-4, -4)
    message, *outcome = await checkin.perform()
    assert outcome == [balance, records]
    assert "抽到 **-4** 积分" in message and "获得了" not in message
    assert ("不会扣成负数" in message) is (balance == 0)


@pytest.mark.parametrize(
    ("bonus", "wording"),
    [(2, "抽到 **-2** 积分"), (4, "获得了 **0** 积分"), (7, "获得了 **3** 积分")],
)
async def test_consecutive_bonus_offsets_negative_draw(
    checkin: Checkin, bonus: int, wording: str
):
    await checkin.env.add_user(
        ME,
        score=30,
        last_checkin=utc_now() - timedelta(days=1),
        consecutive_checkin_count=1,
    )
    await checkin.configure(-4, -4, checkin_consecutive_bonus=bonus)
    message, balance, _ = await checkin.perform()
    assert balance == 30 - 4 + bonus
    assert wording in message and f"基础 -4 + 连签 {bonus}" in message


async def test_lucky_checkin_never_deducts(checkin: Checkin):
    await checkin.env.add_user(ME, score=30)
    await checkin.configure(-5, -1, checkin_lucky_interval=1)
    message, balance, records = await checkin.perform()
    assert "幸运签到" in message
    assert balance > 30
    assert records == [("lucky_checkin", balance - 30)]


@pytest.mark.parametrize(
    ("low", "high", "lowest_roll"), [(-5, 3, 1), (-5, -1, 1), (0, 3, 0), (2, 3, 2)]
)
@pytest.mark.parametrize("pick", [min, max])
def test_lucky_points_start_from_positive_base(
    low: int, high: int, lowest_roll: int, pick: Any
):
    for spec in LUCKY_REWARD_SPECS:
        if spec.category != LuckyRewardCategory.POINTS:
            continue
        reward = calculate_lucky_points_reward(
            spec,
            checkin_min=low,
            checkin_max=high,
            consecutive_bonus=0,
            is_consecutive=False,
            randint_fn=pick,
        )
        highest_roll = max(lowest_roll, high)
        if spec.points_multiplier:
            roll = lowest_roll if pick is min else highest_roll
            assert reward.total == roll * spec.points_multiplier
        else:
            assert reward.total == highest_roll * (4 if pick is min else 6)

"""小游戏奖励：任何名次都不能超出后台设置的范围。"""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from core.database import async_session
from core.time_utils import utc_now
from models.orm import GameAwardRecord, GameRound, GameType, TelegramUser
from services.games.common import RewardTier
from services.games.rewards import GameRewards
from services.reward_service import RewardOption
from tests.games import FIRST, SECOND, THIRD, Player, save_points_only
from tests.support import AppEnv

RANKS: tuple[RewardTier, ...] = ("grand", "standard", "bronze", "participation")


def points(low: int, high: int) -> dict[str, tuple[int, int]]:
    """返回各名次能得到的积分范围。"""
    cfg = {
        "reward_points_enabled": True,
        "reward_points_weight": 1,
        "reward_points_min": low,
        "reward_points_max": high,
        "reward_traffic_enabled": False,
        "reward_extend_enabled": False,
    }
    result = {}
    for tier in RANKS:
        [option] = GameRewards.build_reward_options(cfg, tier=tier)
        result[tier] = (option.points_min, option.points_max)
    return result


@pytest.mark.parametrize(
    ("low", "high", "expected"),
    [
        (5, 10, [(8, 10), (5, 10), (5, 7), (5, 5)]),
        (5, 15, [(10, 15), (5, 15), (5, 10), (5, 5)]),
        (1, 2, [(2, 2), (1, 2), (1, 1), (1, 1)]),
        (10, 10, [(10, 10)] * 4),
    ],
)
def test_points_stay_within_the_configured_range(
    low: int, high: int, expected: list[tuple[int, int]]
):
    assert list(points(low, high).values()) == expected


def test_no_rank_exceeds_the_configured_traffic_and_days():
    cfg = {
        "reward_points_enabled": False,
        "reward_traffic_enabled": True,
        "reward_traffic_weight": 1,
        "reward_traffic_ratio": 0.2,
        "reward_extend_enabled": True,
        "reward_extend_weight": 1,
        "reward_extend_days": 1,
    }

    def values(tier: RewardTier) -> list[float]:
        options: list[RewardOption] = GameRewards.build_reward_options(cfg, tier=tier)
        return [option.traffic_pack_ratio or option.extend_days for option in options]

    assert [values(tier) for tier in RANKS] == [[0.2, 1], [0.2, 1], [0.15, 1], [0.1]]


@pytest.mark.parametrize(("highest", "expected"), [(True, 10), (False, 8)])
async def test_bomb_winner_is_paid_within_the_range(
    games: AppEnv, highest: bool, expected: int
):
    """设置最多 10 分时，主奖曾经可能发出 15 分。"""
    player = Player(games, highest=highest)
    bomb = (await player.start(GameType.BOMB))["bomb"]
    safe = [50, 60] if highest else [60, 50]
    await player.say(SECOND, str(safe[0]))
    await player.say(FIRST, str(safe[1]))
    await player.say(THIRD, str(bomb))
    assert await player.awards() == {FIRST: expected, SECOND: 5}


async def test_sudoku_ranks_are_paid_within_the_range(games: AppEnv):
    player = Player(games, highest=True)
    solution = (await player.start(GameType.SUDOKU))["solution"]
    player.now += timedelta(seconds=60)
    for user_id in (FIRST, SECOND, THIRD):
        solved, message, _ = await player.run(
            "submit_sudoku_solution",
            round_id=player.round_id,
            user_id=user_id,
            username=str(user_id),
            grid=solution,
        )
        assert solved, message
    assert await player.awards() == {FIRST: 10, SECOND: 10, THIRD: 7}


async def test_new_range_applies_from_the_next_round(games: AppEnv, api: Any):
    """进行中的一局仍按开局时的设置发奖。"""
    player = Player(games, highest=True)
    for expected in (10, 6):
        bomb = (await player.start(GameType.BOMB))["bomb"]
        await save_points_only(api, 5, 6)
        await player.say(SECOND, "50")
        await player.say(FIRST, "60")
        await player.say(THIRD, str(bomb))
        assert (await player.awards())[FIRST] == expected


async def test_leaving_the_group_keeps_the_award_records(env: AppEnv):
    """离群会删除成员资料；获奖记录若一并删除，重新入群就能清零当天的次数。"""
    await env.add_user(9)
    async with async_session() as session:
        now = utc_now()
        game = GameRound(
            game_type="chest", chat_id=-1, status="settled", expires_at=now
        )
        session.add(game)
        await session.flush()
        session.add(
            GameAwardRecord(
                round_id=game.id,
                user_id=9,
                reward_category="points",
                reward_summary="5 积分",
            )
        )
        await session.commit()
        await session.delete(await session.get(TelegramUser, 9))
        await session.commit()
    async with async_session() as session:
        [record] = await session.scalars(select(GameAwardRecord))
        assert record.user_id == 9

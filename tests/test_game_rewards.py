"""小游戏奖励：任何名次都不能超出后台设置的范围。"""

import json
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from core.database import async_session
from core.time_utils import utc_now
from models.orm import GameAwardRecord, GameRound, GameType, TelegramUser
from repositories.config_repo import ConfigRepository
from repositories.game_repo import GameRepository
from services.game_service import GameService
from services.games.common import RewardTier
from services.games.rewards import GameRewards
from services.reward_service import RewardOption
from tests.support import AppEnv, login

ADMIN, FIRST, SECOND, THIRD, FOURTH = 1, 11, 12, 13, 14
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


class Player:
    """操作一局小游戏；随机积分固定取上限或下限。"""

    def __init__(self, env: AppEnv, *, highest: bool) -> None:
        self.env = env
        self.highest = highest
        self.now = utc_now()
        self.round_id = 0

    async def run(self, method: str, *args: Any, **kwargs: Any) -> Any:
        async with async_session() as session:
            service = GameService(
                self.env.app,
                session,
                clock=lambda: self.now,
                randint_fn=lambda low, high: high if self.highest else low,
            )
            return await getattr(service, method)(*args, **kwargs)

    async def start(self, game: GameType) -> dict[str, Any]:
        """开始一局并返回其内部状态，例如数独的答案。"""
        started, message, round_obj = await self.run(
            "start_round",
            game,
            trigger_source="manual",
            topic_id=None,
            triggered_by_user_id=ADMIN,
        )
        assert started, message
        self.round_id = round_obj.id
        return json.loads(round_obj.state_json)

    async def say(self, user_id: int, text: str) -> None:
        await self.run(
            "handle_group_message",
            user_id=user_id,
            username=str(user_id),
            text=text,
            topic_id=None,
            is_unscored=False,
        )

    async def awards(self) -> dict[int, int]:
        async with async_session() as session:
            records = await GameRepository(session).list_awards_for_round(self.round_id)
            return {record.user_id: record.points_delta for record in records}


async def save_points_only(api: Any, low: int, high: int) -> None:
    """通过设置接口保存奖励范围，只发积分。"""
    url, headers = "/api/settings/system/games", login(ADMIN)
    body = (await api.get(url, headers=headers)).json()
    body |= {"reward_points_min": low, "reward_points_max": high}
    for kind in ("traffic", "extend", "code_signup", "code_renew"):
        body[f"reward_{kind}_enabled"] = False
    response = await api.post(url, json=body, headers=headers)
    assert response.status_code == 200, response.text


@pytest.fixture
async def games(env: AppEnv, api: Any) -> AppEnv:
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_CHAT_DROP_GAMES] = "true"
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_POINTS] = "true"
    await save_points_only(api, 5, 10)
    return env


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

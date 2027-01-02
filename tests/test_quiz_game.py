"""影视竞猜的抢答：作答次数、按时公布线索与结果。"""

from typing import Any

import pytest

from models.orm import GameRoundStatus, GameType
from repositories.config_repo import ConfigRepository
from tests.games import ADMIN, FIRST, SECOND, Player, add_library
from tests.support import AppEnv

FILM = "流浪地球"


@pytest.fixture
async def player(games: AppEnv) -> Player:
    await games.add_user(FIRST, SECOND)
    await add_library(games, 电影=[FILM])
    return Player(games, highest=True)


async def test_attempts_are_limited(player: Player):
    ConfigRepository.cache["game:quiz_max_attempts"] = "2"
    await player.start(GameType.QUIZ)
    for guess in ("火星救援", "星际穿越"):
        assert await player.say(FIRST, guess) is None
    notices = [await player.say(FIRST, FILM) for _ in range(3)]
    assert "2 次作答机会已用完" in (notices[0] or "")
    assert notices[1:] == [None, None], "只提示一次，继续聊天时不再打扰"
    assert await player.awards() == {}

    await player.say(SECOND, FILM)
    assert await player.awards() == {SECOND: 10}


@pytest.mark.parametrize(
    ("duration", "expected"), [(300, [40, 80]), (60, [20, 40]), (30, [10, 20])]
)
async def test_clues_are_scheduled(player: Player, duration: int, expected: list[int]):
    """限时较短时线索来得更早，最短 30 秒时也在截止前给完。"""
    ConfigRepository.cache["game:quiz_duration_seconds"] = str(duration)
    await player.start(GameType.QUIZ)
    offsets = sorted(
        round((when - player.now).total_seconds())
        for name, when in player.env.scheduler.jobs.items()
        if "stage" in name
    )
    assert offsets == expected


async def test_title_is_revealed_when_nobody_guessed_it(player: Player):
    await player.start(GameType.QUIZ)
    assert FILM not in player.card
    await player.time_out()
    assert (await player.state())["status"] == GameRoundStatus.EXPIRED
    assert "无人猜中" in player.card and FILM in player.card


async def test_another_game_replaces_the_quiz_without_films(games: AppEnv):
    """片库中没有影片时，指定竞猜会说明原因，随机开局则换成其他玩法。"""
    player = Player(games, highest=True)
    options: dict[str, Any] = {
        "trigger_source": "manual",
        "topic_id": None,
        "triggered_by_user_id": ADMIN,
    }
    started, message, _ = await player.run("start_round", GameType.QUIZ, **options)
    assert not started and "暂不可用" in message
    for name in GameType:
        if name not in (GameType.QUIZ, GameType.CHEST):
            ConfigRepository.cache[f"game:{name}_enabled"] = "false"
    started, _, round_obj = await player.run("start_round", None, **options)
    assert started and round_obj.game_type == GameType.CHEST
    assert not any("stage" in name for name in games.scheduler.jobs), "只有竞猜有线索"

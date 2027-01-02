"""全群打 Boss：伤害、次数与间隔，打倒后按贡献发奖。"""

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from bot.games import boss_attack_callback_handler
from core.randomness import randint, random
from models.orm import GameRoundStatus, GameType
from repositories.config_repo import ConfigRepository
from services.games import follow
from services.games.boss import AttackResult
from services.games.boss_rules import create_boss, roll_damage
from tests.games import ADMIN, FIRST, FOURTH, SECOND, THIRD, Player
from tests.giveaways import click
from tests.support import AppEnv


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(follow, "_REFRESH_INTERVAL_SECONDS", 0.0)


def set_boss(**values: int) -> None:
    for name, value in values.items():
        ConfigRepository.cache[f"game:boss_{name}"] = str(value)


async def attack(player: Player, user_id: int) -> AttackResult:
    """过了间隔时间后攻击一次；每次 16 伤害，没有暴击。"""
    player.now += timedelta(seconds=5)
    return await player.run(
        "handle_boss_attack", player.round_id, user_id, f"u{user_id}"
    )


async def start(games: AppEnv, **values: int) -> Player:
    set_boss(**values)
    player = Player(games, highest=True, random_fn=lambda: 0.99)
    await player.start(GameType.BOSS)
    return player


@pytest.mark.parametrize(("players", "attacks"), [(1, 10), (3, 10), (10, 5)])
def test_the_expected_number_of_players_can_win(players: int, attacks: int):
    boss = create_boss("x", players=players, max_attacks=attacks, interval_seconds=3)
    wins = sum(
        sum(roll_damage(randint, random)[0] for _ in range(players * attacks))
        >= boss["max_hp"]
        for _ in range(400)
    )
    assert wins > 340
    # 少一半人时打不倒
    assert players * attacks // 2 * 13.8 < boss["max_hp"]


async def test_rewards_follow_the_contribution(games: AppEnv):
    """伤害最高的人得主奖，最后一击次之，其余参与的人得参与奖。"""
    player = await start(games, players=1, max_attacks=9)
    hp = (await player.state())["max_hp"]
    assert hp == 100
    for user_id in (FIRST, FIRST, FIRST, SECOND, THIRD, THIRD):
        assert (await attack(player, user_id)).is_hit
    assert (await player.state())["hp"] == 4
    last = await attack(player, SECOND)
    assert "造成 4 伤害" in last.message and "最后一击" in last.message

    assert await player.awards() == {FIRST: 10, SECOND: 10, THIRD: 5}
    state = await player.state()
    assert state["status"] == GameRoundStatus.SETTLED
    assert sum(f["damage"] for f in state["fighters"].values()) == hp
    lines = player.card.splitlines()
    assert "被 3 人合力打倒" in lines[1]
    assert "u11" in lines[3] and "48 伤害" in lines[3] and "伤害最高" in lines[3]
    assert "u13" in lines[4] and "32 伤害" in lines[4] and "最后一击" not in lines[4]
    assert "u12" in lines[5] and "20 伤害" in lines[5] and "最后一击" in lines[5]
    assert not (await attack(player, FOURTH)).is_hit


async def test_one_person_can_be_both_best_and_last(games: AppEnv):
    player = await start(games, players=1, max_attacks=9)
    await attack(player, SECOND)
    for _ in range(6):
        await attack(player, FIRST)
    assert await player.awards() == {FIRST: 10, SECOND: 5}


async def test_critical_hits_deal_double_damage(games: AppEnv):
    set_boss(players=10)
    player = Player(games, highest=True, random_fn=lambda: 0.0)
    await player.start(GameType.BOSS)
    assert "暴击！造成 32 伤害" in (await attack(player, FIRST)).message
    state = await player.state()
    assert state["max_hp"] - state["hp"] == 32


async def test_attacks_are_limited(games: AppEnv):
    player = await start(games, max_attacks=2, attack_interval_seconds=3)
    assert "还能攻击 1 次" in (await attack(player, FIRST)).message
    early = await player.run("handle_boss_attack", player.round_id, FIRST, "x")
    assert early == AttackResult("还在蓄力，3 秒后再攻击。"), "只短暂提示，不弹窗"
    other = await player.run("handle_boss_attack", player.round_id, SECOND, "x")
    assert other.is_hit, "每个人的间隔各自计算"
    assert (await attack(player, FIRST)).is_hit
    used_up = await attack(player, FIRST)
    assert not used_up.is_hit and "次数已用完" in used_up.message
    assert (await player.state())["fighters"][str(FIRST)]["hits"] == 2


async def test_no_reward_when_the_boss_survives(games: AppEnv):
    player = await start(games)
    await attack(player, FIRST)
    await player.time_out()
    assert await player.awards() == {}
    assert (await player.state())["status"] == GameRoundStatus.EXPIRED
    assert "逃走" in player.card and "还剩" in player.card
    player.now -= timedelta(hours=1)
    assert not (await attack(player, FIRST)).is_hit


async def test_late_attack_ends_the_round(games: AppEnv):
    player = await start(games)
    player.now += timedelta(hours=1)
    assert "逃走" in (await attack(player, FIRST)).message
    assert (await player.state())["status"] == GameRoundStatus.EXPIRED


async def test_people_over_the_daily_limit_can_still_help(games: AppEnv):
    ConfigRepository.cache["game:daily_award_limit"] = "1"
    for is_first_round in (True, False):
        player = await start(games, players=1, max_attacks=9)
        first = await attack(player, FIRST)
        for user_id in (FIRST, FIRST, FIRST, FIRST, FIRST, SECOND):
            await attack(player, user_id)
        assert ("只能助攻" in first.message) != is_first_round
        expected = {FIRST: 10, SECOND: 10} if is_first_round else {}
        assert await player.awards() == expected
        assert ("今日获奖次数已满" in player.card) != is_first_round


async def test_admins_are_kept_out_when_configured(games: AppEnv):
    ConfigRepository.cache["game:allow_admin_participate"] = "false"
    player = await start(games)
    assert not (await attack(player, ADMIN)).is_hit
    assert (await player.state())["fighters"] == {}


async def test_everyone_clicking_at_once(games: AppEnv):
    """同时点击不会漏掉伤害，也不会重复发奖；卡片只更新少数几次。"""
    await start(games, players=4, max_attacks=5)
    messages = await asyncio.gather(
        *(click(boss_attack_callback_handler, games, uid) for uid in range(100, 130))
    )
    await games.settle()
    player = Player(games, highest=True)
    player.round_id = 1
    state = await player.state()
    dealt = sum(fighter["damage"] for fighter in state["fighters"].values())
    assert dealt == state["max_hp"] - state["hp"]
    assert len(state["fighters"]) == sum("伤害" in message for message in messages)
    if state["status"] == GameRoundStatus.SETTLED:
        assert set(await player.awards()) == {int(uid) for uid in state["fighters"]}
    edits = [name for name, *_ in games.telegram.calls if name == "edit_message"]
    assert 1 <= len(edits) <= 10


async def test_card_catches_up_after_the_last_attack(games: AppEnv):
    player = await start(games)
    await attack(player, FIRST)
    await attack(player, SECOND)
    await games.settle()
    hp = (await player.state())["hp"]
    assert f"{hp}/" in player.card and "已有 2 人参战" in player.card


async def test_people_outside_the_group_cannot_attack(
    games: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    player = await start(games)

    async def leave(_user_id: int) -> Any:
        return None

    monkeypatch.setattr(games.telegram, "get_participant", leave, raising=False)
    assert "伤害" not in await click(boss_attack_callback_handler, games, FIRST)
    assert (await player.state())["fighters"] == {}

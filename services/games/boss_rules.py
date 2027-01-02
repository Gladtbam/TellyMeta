"""全群打 Boss：生命值、伤害、发奖名单与卡片。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from telethon import Button

from core.telegram_message import TelegramMessage
from models.orm import GameAwardRecord, GameRound
from services.games.card_parts import (
    Buttons,
    claim_buttons,
    deadline,
    reward_note,
    ungranted_lines,
)
from services.games.common import RewardTier

BOSSES = (
    "🐢 缓冲巨兽",
    "😈 剧透恶魔",
    "🐉 片荒魔龙",
    "👻 黑屏幽灵",
    "📺 雪花电视怪",
    "🦠 广告史莱姆",
    "🦑 字幕错位海怪",
    "💤 催更睡魔",
)
_MIN_DAMAGE, _MAX_DAMAGE = 8, 16
_CRITICAL_CHANCE = 0.15
_AVERAGE_DAMAGE = (_MIN_DAMAGE + _MAX_DAMAGE) / 2 * (1 + _CRITICAL_CHANCE)
# 留出两成余量：人数刚好、伤害略低于平均时也能打倒
_HP_MARGIN = 0.8

_BAR_LENGTH = 10
_SHOWN_FIGHTERS = 5
_SHOWN_WINNERS = 10


def create_boss(
    name: str, *, players: int, max_attacks: int, interval_seconds: int
) -> dict[str, Any]:
    """生成一个约需 ``players`` 人打满次数才能打倒的 Boss。"""
    hp = max(10, round(players * max_attacks * _AVERAGE_DAMAGE * _HP_MARGIN / 10) * 10)
    return {
        "boss": name,
        "max_hp": hp,
        "hp": hp,
        "max_attacks": max_attacks,
        "interval_seconds": interval_seconds,
        "fighters": {},
    }


def roll_damage(
    randint_fn: Callable[[int, int], int], random_fn: Callable[[], float]
) -> tuple[int, bool]:
    """随机得出一次攻击的伤害，以及是否暴击。"""
    damage = randint_fn(_MIN_DAMAGE, _MAX_DAMAGE)
    is_critical = random_fn() < _CRITICAL_CHANCE
    return damage * 2 if is_critical else damage, is_critical


def rank_fighters(state: dict[str, Any]) -> list[int]:
    """参与者按伤害从高到低排列，相同时先出手的在前。"""
    fighters: dict[str, dict[str, Any]] = state["fighters"]
    return [
        int(uid)
        for uid, _ in sorted(
            fighters.items(), key=lambda entry: entry[1]["damage"], reverse=True
        )
    ]


def list_boss_winners(state: dict[str, Any]) -> list[tuple[int, RewardTier]]:
    """打倒后依次发奖的人与档位：伤害最高、最后一击，然后是其他参与者。"""
    best, *others = rank_fighters(state)
    killer = state["killer_id"]
    winners: list[tuple[int, RewardTier]] = [(best, "grand")]
    if killer != best:
        winners.append((killer, "standard"))
    return winners + [(uid, "participation") for uid in others if uid != killer]


def _name_fighter(state: dict[str, Any], user_id: int) -> str:
    return state["fighters"][str(user_id)]["name"]


def _list_live_lines(round_obj: GameRound, state: dict[str, Any]) -> list[str]:
    hp, max_hp = state["hp"], state["max_hp"]
    filled = -(-hp * _BAR_LENGTH // max_hp)  # 向上取整，还有生命时至少显示一格
    lines = [
        "⚔️ **【限时小游戏 · 全群打 Boss】**",
        f"**{state['boss']}** 出现了！",
        f"❤️ {'🟥' * filled}{'⬜' * (_BAR_LENGTH - filled)} **{hp}/{max_hp}**",
        f"大家一起点下方按钮攻击，每人最多 {state['max_attacks']} 次，截止 {deadline(round_obj)}。",
        "打倒后参与的人都有奖励，伤害最高和打出最后一击的人奖励更好；没打倒就没有奖励。",
    ]
    if ranking := rank_fighters(state):
        lines += ["", f"已有 {len(ranking)} 人参战："]
        for place, uid in enumerate(ranking[:_SHOWN_FIGHTERS], start=1):
            damage = state["fighters"][str(uid)]["damage"]
            lines.append(
                TelegramMessage.render_markdown(
                    t"{place}. {_name_fighter(state, uid)} — {damage} 伤害"
                )
            )
    return lines


def _list_result_lines(
    state: dict[str, Any], awards: Sequence[GameAwardRecord]
) -> list[str]:
    ranking = rank_fighters(state)
    killer = state.get("killer_id")
    if killer is None:
        lines = [
            TelegramMessage.render_markdown(
                t"**{state['boss']}** 还剩 **{state['hp']}/{state['max_hp']}** 生命。"
            )
        ]
        if ranking:
            lines.append(f"共有 {len(ranking)} 人参战，就差一点，下次再来！")
        return lines

    lines = [f"**{state['boss']}** 被 {len(ranking)} 人合力打倒了！", ""]
    rewards = {award.user_id: award for award in awards}
    shown = ranking[:_SHOWN_WINNERS]
    if killer not in shown:
        shown.append(killer)
    for uid in shown:
        titles = [
            title
            for title, is_held in (
                ("👑 伤害最高", uid == ranking[0]),
                ("🗡️ 最后一击", uid == killer),
            )
            if is_held
        ]
        fighter = state["fighters"][str(uid)]
        name = TelegramMessage.render_markdown(
            t"{ranking.index(uid) + 1}. [{fighter['name']}](tg://user?id={uid})"
        )
        parts = [f"{fighter['damage']} 伤害", *titles, reward_note(rewards.get(uid))]
        lines.append(" ".join([name, *filter(None, parts)]))
    if hidden := len(ranking) - len(shown):
        lines.append(f"另有 {hidden} 人参战，没有全部列出。")
    names = {uid: fighter["name"] for uid, fighter in state["fighters"].items()}
    return lines + ungranted_lines(state, names)


def render_boss_card(
    round_obj: GameRound,
    state: dict[str, Any],
    awards: Sequence[GameAwardRecord],
    *,
    ended_reason: str | None = None,
) -> tuple[str, Buttons | None]:
    """生成「全群打 Boss」的卡片。"""
    if ended_reason is None:
        attack = Button.inline("⚔️ 攻击", data=f"game:boss:{round_obj.id}".encode())
        return "\n".join(_list_live_lines(round_obj, state)), [[attack]]
    title = TelegramMessage.render_markdown(t"⚔️ **【全群打 Boss · {ended_reason}】**")
    lines = [title, *_list_result_lines(state, awards)]
    return "\n".join(lines), claim_buttons(awards) or None

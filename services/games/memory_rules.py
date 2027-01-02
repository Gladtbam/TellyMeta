"""海报翻牌：名次与卡片。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from core.telegram_message import TelegramMessage
from models.orm import GameAwardRecord, GameRound
from services.games.card_parts import (
    Buttons,
    claim_buttons,
    deadline,
    page_buttons,
    reward_note,
)

_SHOWN_PLAYERS = 10


def rank_results(state: dict[str, Any]) -> list[int]:
    """翻完的人按步数从少到多排列，步数相同时用时短的在前。"""
    results: dict[str, dict[str, Any]] = state["results"]
    return [
        int(uid)
        for uid, _ in sorted(
            results.items(), key=lambda entry: (entry[1]["steps"], entry[1]["seconds"])
        )
    ]


def render_memory_card(
    round_obj: GameRound,
    state: dict[str, Any],
    awards: Sequence[GameAwardRecord],
    *,
    ended_reason: str | None = None,
) -> tuple[str, Buttons | None]:
    """生成「海报翻牌」的卡片。"""
    ranking = rank_results(state)
    if ended_reason is None:
        lines = [
            "🃏 **【限时小游戏 · 海报翻牌】**",
            f"在小程序里翻开 {state['pairs']} 对海报，每次翻两张，相同就消除。",
            f"截止 {deadline(round_obj)} 时，步数最少的前 **{state['max_winners']}** 名获奖，步数相同时用时短的在前。",
        ]
        if ranking:
            lines += ["", "目前排名："]
    else:
        lines = [
            TelegramMessage.render_markdown(t"🃏 **【海报翻牌 · {ended_reason}】**"),
            f"共有 {len(ranking)} 人翻完："
            if ranking
            else "没有人翻完，下次继续挑战！",
        ]

    rewards = {award.user_id: award for award in awards}
    for place, uid in enumerate(ranking[:_SHOWN_PLAYERS], start=1):
        result = state["results"][str(uid)]
        line = TelegramMessage.render_markdown(
            t"{place}. [{result['name']}](tg://user?id={uid}) {result['steps']} 步，{result['seconds']} 秒"
        )
        lines.append(f"{line} {reward_note(rewards.get(uid))}".rstrip())

    buttons = claim_buttons(awards)
    if ended_reason is None:
        buttons = page_buttons(round_obj, "🃏 打开小程序翻牌") + buttons
    return "\n".join(lines), buttons or None

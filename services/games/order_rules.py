"""影视排序：题目与卡片。"""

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
    ranked_award_lines,
)
from services.games.library import Poster


def create_order(posters: Sequence[Poster]) -> dict[str, Any]:
    """生成题目；``posters`` 的上映年份都已知且互不相同。"""
    years = [poster.year or 0 for poster in posters]
    return {
        "films": [
            {"title": poster.title, "kind": poster.kind, "year": year}
            for poster, year in zip(posters, years, strict=True)
        ],
        # 从最早到最晚，各部影片在上面列表中的位置
        "answer": sorted(range(len(years)), key=years.__getitem__),
    }


def render_order_card(
    round_obj: GameRound,
    state: dict[str, Any],
    awards: Sequence[GameAwardRecord],
    *,
    ended_reason: str | None = None,
) -> tuple[str, Buttons | None]:
    """生成「影视排序」的卡片；结束后公布正确的顺序。"""
    films: list[dict[str, Any]] = state["films"]
    max_winners = state["max_winners"]
    if ended_reason is None:
        lines = [
            "🎞️ **【限时小游戏 · 影视排序】**",
            f"哪部最早上映？在小程序里把这 {len(films)} 部影视按首次上映的年份从早到晚排好：",
            *(TelegramMessage.render_markdown(t"• 《{f['title']}》") for f in films),
            f"前 **{max_winners}** 名排对的人获奖，每人可提交 {state['max_attempts']} 次，截止 {deadline(round_obj)}。",
            f"已排对：**{len(awards)}/{max_winners}**",
        ]
    else:
        lines = [
            TelegramMessage.render_markdown(t"🎞️ **【影视排序 · {ended_reason}】**"),
            "正确顺序：",
            *(
                TelegramMessage.render_markdown(
                    t"{place}. 《{films[index]['title']}》 {films[index]['year']}"
                )
                for place, index in enumerate(state["answer"], start=1)
            ),
        ]
        if not awards:
            lines.append("本局没有人排对，下次继续挑战！")
    if awards:
        lines += ["", *ranked_award_lines(awards, state["winner_names"])]

    buttons = claim_buttons(awards)
    if ended_reason is None:
        buttons = page_buttons(round_obj, "🎞️ 打开小程序排序") + buttons
    return "\n".join(lines), buttons or None

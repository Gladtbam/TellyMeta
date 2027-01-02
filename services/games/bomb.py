"""数字炸弹。"""

from __future__ import annotations

import json
from typing import Any

from core.telegram_message import TelegramMessage
from models.orm import (
    GameRoundStatus,
    GameType,
)
from services.games.common import (
    RewardTier,
    parse_json_dict,
)
from services.games.rounds import GameRounds


def _list_bomb_winners(
    state: dict[str, Any], winner_id: int | None, *, exploded_id: int | None = None
) -> list[tuple[int, RewardTier]]:
    """主奖得主，以及开启参与奖时其余安全报数的人；踩中炸弹的人没有奖励。"""
    if winner_id is None:
        return []
    winners: list[tuple[int, RewardTier]] = [(winner_id, "grand")]
    if state.get("participation_reward", True):
        winners.extend(
            (user_id, "participation")
            for user_id in state.get("safe_participant_ids") or []
            if user_id not in (winner_id, exploded_id)
        )
    return winners


class BombGame(GameRounds):
    """处理群内报数。"""

    async def _handle_bomb_guess(
        self,
        round_id: int,
        *,
        user_id: int,
        username: str,
        text: str,
    ) -> str | None:
        """处理「数字炸弹」同话题纯整数报数：范围校验、禁连报、踩雷不扣分与排雷绝杀。

        Args:
            round_id: 当前进行中的数字炸弹游戏局 ID。
            user_id: 报数的 Telegram 用户 ID。
            username: 报数者展示名称。
            text: 消息正文（非 ASCII 纯数字直接忽略）。

        Returns:
            若命中范围越界、连报或管理员禁参规则则返回 10 秒短提示文案；否则返回 ``None``。

        副作用：更新安全区间并节流编辑主群卡片；踩雷或排雷绝杀时发放奖励并结榜。
        """
        stripped = text.strip()
        if not stripped.isascii() or not stripped.isdigit():
            return None
        guess = int(stripped)

        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if (
                round_obj is None
                or round_obj.game_type != GameType.BOMB
                or round_obj.status != GameRoundStatus.ACTIVE
            ):
                return None

            if self.clock() >= round_obj.expires_at:
                await self._settle_bomb_timeout_locked(round_obj)
                return None

            cfg = await self._resolve_round_config(round_obj)
            # 若已禁止管理员参与，前置拦截避免管理员误缩区间、引爆或排雷导致主奖落空
            if self._is_admin_blocked(user_id, cfg):
                return "管理员当前已设为不参与小游戏。"

            state = parse_json_dict(round_obj.state_json)
            low = int(state.get("low", 1))
            high = int(state.get("high", 100))
            bomb = int(state.get("bomb", 1))

            if guess < low or guess > high:
                return f"当前安全区间是 `{low} ~ {high}`，请发送区间内的整数！"

            last_guesser_id = state.get("last_guesser_id")
            if last_guesser_id == user_id:
                return "不能连续两次报数，请等其他群友报数后再出手！"

            names: dict[str, str] = state.setdefault("participant_names", {})
            names[str(user_id)] = username or str(user_id)

            # 情况 1：踩中炸弹 -> 趣味爆炸不扣分，前一位安全报数者获主奖
            if guess == bomb:
                state["exploded_user_id"] = user_id
                round_obj.state_json = json.dumps(state, ensure_ascii=False)
                await self.game_repo.save_round(round_obj)
                await self._grant_winners(
                    round_obj=round_obj,
                    state=state,
                    cfg=cfg,
                    winners=_list_bomb_winners(
                        state, last_guesser_id, exploded_id=user_id
                    ),
                )
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="炸弹引爆",
                )
                return None

            # 情况 2：安全报数 -> 收缩区间并记录参与者
            if guess < bomb:
                low = guess + 1
            else:
                high = guess - 1
            state["low"] = low
            state["high"] = high
            state["safe_count"] = int(state.get("safe_count", 0)) + 1
            state["last_guesser_id"] = user_id
            safe_ids: list[int] = state.setdefault("safe_participant_ids", [])
            if user_id not in safe_ids:
                safe_ids.append(user_id)
            recent_logs: list[str] = state.setdefault("recent_logs", [])
            guesser_display = names[str(user_id)]
            recent_logs.append(
                TelegramMessage.render_markdown(
                    t"• {guesser_display} 报数 `{guess}` → 新区间 `{low} ~ {high}`"
                )
            )
            if len(recent_logs) > 5:
                del recent_logs[:-5]

            # 情况 3：逼窄至仅剩炸弹本身 -> 立刻触发「排雷绝杀」收口发主奖，彻底消除死锁
            if low == high == bomb:
                state["defuser_user_id"] = user_id
                round_obj.state_json = json.dumps(state, ensure_ascii=False)
                await self.game_repo.save_round(round_obj)
                await self._grant_winners(
                    round_obj=round_obj,
                    state=state,
                    cfg=cfg,
                    winners=_list_bomb_winners(state, user_id),
                )
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="排雷绝杀",
                )
                return None

            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)
            card_text, buttons = self._render_bomb_card(round_obj, state, [])
            await self._send_or_edit_card(
                round_obj, card_text, buttons=buttons, force=False
            )
            return None

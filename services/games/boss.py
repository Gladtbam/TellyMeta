"""全群打 Boss。"""

from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any, NamedTuple

from models.orm import GameRoundStatus, GameType
from services.games.boss_rules import list_boss_winners, roll_damage
from services.games.common import parse_json_dict
from services.games.follow import refresh_card_soon
from services.games.rounds import GameRounds


class AttackResult(NamedTuple):
    """一次点击的结果。

    Attributes:
        message: 展示给点击者的文字。
        is_hit: 是否打中。
        is_notice: 是否需要弹窗，只用于不能继续参与的情况；等待间隔时只短暂提示。
    """

    message: str
    is_hit: bool = False
    is_notice: bool = False


class BossGame(GameRounds):
    """处理攻击按钮，打倒后给参与的人发奖。"""

    async def handle_boss_attack(
        self, round_id: int, user_id: int, username: str
    ) -> AttackResult:
        """攻击一次；生命值降到 0 时立即发奖并结束本局。"""
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if (
                round_obj is None
                or round_obj.game_type != GameType.BOSS
                or round_obj.status != GameRoundStatus.ACTIVE
            ):
                return AttackResult("这一局已经结束啦！", is_notice=True)
            now = self.clock()
            if now >= round_obj.expires_at:
                await self._settle_timeout_locked(round_obj)
                return AttackResult("时间到，Boss 已经逃走了！", is_notice=True)
            cfg = await self._resolve_round_config(round_obj)
            if self._is_admin_blocked(user_id, cfg):
                return AttackResult("管理员当前已设为不参与小游戏。", is_notice=True)

            state = parse_json_dict(round_obj.state_json)
            fighters: dict[str, dict[str, Any]] = state["fighters"]
            fighter: dict[str, Any] | None = fighters.get(str(user_id))
            note = ""
            if fighter is None:
                fighter = {"name": username or str(user_id), "damage": 0, "hits": 0}
                is_eligible, _ = await self._check_user_award_eligibility(
                    round_obj=round_obj, user_id=user_id, cfg=cfg
                )
                if not is_eligible:
                    note = "你今天的获奖次数已满，这局只能助攻。"
            elif fighter["hits"] >= state["max_attacks"]:
                return AttackResult(
                    "你的攻击次数已用完，剩下的交给其他人吧！", is_notice=True
                )
            else:
                elapsed = now - datetime.fromisoformat(fighter["last_hit_at"])
                wait = state["interval_seconds"] - elapsed.total_seconds()
                if wait > 0:
                    return AttackResult(f"还在蓄力，{math.ceil(wait)} 秒后再攻击。")

            damage, is_critical = roll_damage(self.randint_fn, self.random_fn)
            damage = min(damage, state["hp"])
            state["hp"] -= damage
            fighter |= {
                "damage": fighter["damage"] + damage,
                "hits": fighter["hits"] + 1,
                "last_hit_at": now.isoformat(),
            }
            fighters[str(user_id)] = fighter
            is_defeated = state["hp"] == 0
            if is_defeated:
                state["killer_id"] = user_id
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

            hit = f"{'💥 暴击！' if is_critical else '⚔️ '}造成 {damage} 伤害"
            if is_defeated:
                await self._grant_winners(
                    round_obj=round_obj,
                    state=state,
                    cfg=cfg,
                    winners=list_boss_winners(state),
                )
                await self._finalize_round_locked(
                    round_obj, status=GameRoundStatus.SETTLED, ended_reason="已打倒"
                )
                return AttackResult(f"{hit}，你打出了最后一击！", is_hit=True)
        refresh_card_soon(self.app, round_id)
        left = state["max_attacks"] - fighter["hits"]
        return AttackResult(
            f"{hit}，Boss 还剩 {state['hp']}。你还能攻击 {left} 次。{note}", is_hit=True
        )

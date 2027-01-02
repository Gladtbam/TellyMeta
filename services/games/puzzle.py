"""在小程序中进行的玩法共用的页面数据与发奖。"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from core.time_utils import to_utc
from models.orm import GameAwardClaimStatus, GameRound, GameRoundStatus
from services.games.common import parse_json_dict, rank_tier
from services.games.rounds import GameRounds


class PuzzleGames(GameRounds):
    """数独、影视排序与海报翻牌的公共部分。"""

    async def _expire_if_past_deadline_locked(
        self, round_obj: GameRound, now: datetime
    ) -> bool:
        """进行中的一局已过截止时间时立即结算，并返回 ``True``。"""
        if round_obj.status != GameRoundStatus.ACTIVE or now < round_obj.expires_at:
            return False
        await self._settle_timeout_locked(round_obj)
        return True

    async def _note_first_view_locked(
        self, round_obj: GameRound, state: dict[str, Any], user_id: int, now: datetime
    ) -> None:
        """记下某人第一次看到题目的时间，作为用时的起点。"""
        first_viewed: dict[str, str] = state.setdefault("first_viewed_at", {})
        if round_obj.status != GameRoundStatus.ACTIVE or str(user_id) in first_viewed:
            return
        first_viewed[str(user_id)] = now.isoformat()
        round_obj.state_json = json.dumps(state, ensure_ascii=False)
        await self.game_repo.save_round(round_obj)

    @staticmethod
    def _measure_solve_seconds(
        round_obj: GameRound, state: dict[str, Any], user_id: int, now: datetime
    ) -> float:
        """从第一次看到题目到现在的秒数；没有打开过题目时从开局算起。"""
        started_at = round_obj.started_at
        if viewed := (state.get("first_viewed_at") or {}).get(str(user_id)):
            with contextlib.suppress(ValueError):
                started_at = to_utc(datetime.fromisoformat(viewed))
        return max(0.0, (now - started_at).total_seconds())

    async def _build_round_view(
        self,
        round_obj: GameRound,
        user_id: int,
        now: datetime,
        names: Mapping[str, str],
    ) -> dict[str, Any]:
        """各玩法页面都要显示的内容：状态、剩余时间、获奖名单与本人的结果。"""
        awards = await self.game_repo.list_awards_for_round(round_obj.id)
        mine = next((award for award in awards if award.user_id == user_id), None)
        is_active = round_obj.status == GameRoundStatus.ACTIVE
        no_reward_reason = ""
        if is_active and mine is None:
            _, no_reward_reason = await self._check_user_award_eligibility(
                round_obj=round_obj,
                user_id=user_id,
                cfg=await self._resolve_round_config(round_obj),
            )
        remaining = int((round_obj.expires_at - now).total_seconds())
        return {
            "round_id": round_obj.id,
            "status": round_obj.status,
            "remaining_seconds": max(0, remaining) if is_active else 0,
            "already_won": mine is not None,
            "my_reward_summary": mine.reward_summary if mine else None,
            "my_pending_claim": mine is not None
            and mine.claim_status == GameAwardClaimStatus.PENDING_CLAIM,
            "no_reward_reason": no_reward_reason,
            "winners": [
                {
                    "rank": award.rank,
                    "user_id": award.user_id,
                    "user_name": names.get(str(award.user_id)) or str(award.user_id),
                    "elapsed_seconds": award.elapsed_seconds,
                    "reward_summary": award.reward_summary,
                }
                for award in awards
            ],
        }

    async def _award_solver_locked(
        self,
        round_obj: GameRound,
        *,
        user_id: int,
        username: str,
        elapsed: float,
        cfg: dict[str, Any],
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """按完成的先后发奖，更新群里的榜单；名额已满时结束本局。

        Args:
            round_obj: 进行中的一局，调用前已确认本人有资格获奖且还有名额。
            user_id: 完成的人。
            username: 展示名称。
            elapsed: 用时（秒）。
            cfg: 开局时的设置。

        Returns:
            是否获奖、展示给本人的消息，以及获奖时的名次、用时与奖励。
        """
        rank = len(await self.game_repo.list_awards_for_round(round_obj.id)) + 1
        granted, award = await self._grant_and_record_award(
            round_obj=round_obj,
            user_id=user_id,
            rank=rank,
            tier=rank_tier(rank),
            cfg=cfg,
            elapsed_seconds=round(elapsed, 1),
        )
        if award is None:
            return False, self._format_ungranted_hint(granted), None

        state = parse_json_dict(round_obj.state_json)
        state.setdefault("winner_names", {})[str(user_id)] = username or str(user_id)
        round_obj.state_json = json.dumps(state, ensure_ascii=False)
        await self.game_repo.save_round(round_obj)

        is_pending = award.claim_status == GameAwardClaimStatus.PENDING_CLAIM
        awards = await self.game_repo.list_awards_for_round(round_obj.id)
        if len(awards) >= max(1, int(state.get("max_winners", 3))):
            await self._finalize_round_locked(
                round_obj, status=GameRoundStatus.SETTLED, ended_reason="名额已满"
            )
        else:
            text, buttons = self._render_card(round_obj, state, awards)
            # 激活码没能私聊送达时立即更新，让补领按钮马上出现
            await self._send_or_edit_card(
                round_obj, text, buttons=buttons, force=is_pending
            )

        message = (
            f"🎉 恭喜第 {rank} 名通关！获得 {granted.summary_text}，但私聊未送达，请先向 Bot 发送 /start 后在主群卡片点击补领按钮。"
            if is_pending
            else f"🎉 恭喜第 {rank} 名通关（用时 {elapsed:.1f} 秒）！获得：{granted.summary_text}！"
        )
        return (
            True,
            message,
            {
                "rank": rank,
                "elapsed_seconds": round(elapsed, 1),
                "reward_summary": granted.summary_text,
                "pending_claim": is_pending,
            },
        )

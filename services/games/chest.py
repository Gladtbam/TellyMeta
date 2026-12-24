"""拼手气开宝箱。"""

from __future__ import annotations

import json

from models.orm import (
    GameAwardClaimStatus,
    GameRoundStatus,
    GameType,
)
from services.games.common import (
    parse_json_dict,
)
from services.games.rounds import GameRounds


class ChestGame(GameRounds):
    """处理开宝箱按钮。"""

    async def handle_chest_claim(
        self,
        round_id: int,
        user_id: int,
        username: str,
    ) -> tuple[bool, str]:
        """处理「拼手气开宝箱」内联按钮点击：先检上限不占名额，领完自动结榜标出手气最佳。

        Args:
            round_id: 目标宝箱游戏局 ID。
            user_id: 点击抢夺的 Telegram 用户 ID。
            username: 用于榜单展示的用户名称。

        Returns:
            ``(accepted, toast_message)`` 二元组；拒绝时返回弹窗提示且绝不消耗宝箱名额。

        副作用：发放奖励并落库，节流原地更新主群卡片；名额抢光时立即结榜并移除超时任务。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if (
                round_obj is None
                or round_obj.game_type != GameType.CHEST
                or round_obj.status != GameRoundStatus.ACTIVE
            ):
                return False, "这个宝箱已经结束或失效啦！"

            now = self.clock()
            if now >= round_obj.expires_at:
                await self._settle_timeout_locked(round_obj)
                return False, "手慢了一步，宝箱已截止！"

            cfg = await self._resolve_round_config(round_obj)

            state = parse_json_dict(round_obj.state_json)
            total_slots = max(1, int(state.get("total_slots", 5)))
            awards = await self.game_repo.list_awards_for_round(round_obj.id)
            if len(awards) >= total_slots:
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="已抢光",
                )
                return False, "手慢了一步，宝箱已经被抢光啦！"

            ok_elig, reason = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=user_id, cfg=cfg
            )
            if not ok_elig:
                return False, reason

            granted, award = await self._grant_and_record_award(
                round_obj=round_obj,
                user_id=user_id,
                rank=len(awards) + 1,
                tier="standard",
                cfg=cfg,
            )
            if not granted.granted or award is None:
                return False, self._format_ungranted_hint(granted)

            winner_names: dict[str, str] = state.setdefault("winner_names", {})
            winner_names[str(user_id)] = username or str(user_id)
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

            updated_awards = await self.game_repo.list_awards_for_round(round_obj.id)
            if len(updated_awards) >= total_slots:
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="已抢光",
                )
            else:
                text, buttons = self._render_chest_card(
                    round_obj, state, updated_awards
                )
                # 若本次产生待私聊补领的激活码，跳过 1.5s 编辑节流确保补领按钮立即挂载到主群卡片
                await self._send_or_edit_card(
                    round_obj,
                    text,
                    buttons=buttons,
                    force=(award.claim_status == GameAwardClaimStatus.PENDING_CLAIM),
                )

            if award.claim_status == GameAwardClaimStatus.PENDING_CLAIM:
                return (
                    True,
                    f"🎉 获得 {granted.summary_text}！但私聊未送达，请先私聊 Bot 发送 /start 后点击下方补领按钮。",
                )
            return True, f"🎉 恭喜获得：{granted.summary_text}！"

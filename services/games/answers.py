"""在群里发送文字抢答的玩法：影视竞猜与脑筋急转弯。"""

from __future__ import annotations

import json

from models.orm import (
    GameRoundStatus,
    GameType,
)
from services.games.common import (
    parse_json_dict,
)
from services.games.quiz_media import is_quiz_answer_match
from services.games.riddle_rules import could_be_answer, is_riddle_answer
from services.games.rounds import NEARBY_MESSAGES, GameRounds


class AnswerGames(GameRounds):
    """处理抢答与分阶段线索，第一个答对的人获奖。"""

    async def _handle_answer(
        self,
        round_id: int,
        *,
        user_id: int,
        username: str,
        text: str,
    ) -> str | None:
        """判断一条群消息是否答对；答对时发奖、公布答案并结束本局。

        Args:
            round_id: 进行中的一局。
            user_id: 发言的人。
            username: 展示名称。
            text: 消息正文。

        Returns:
            作答次数刚用完时提示一次；之后继续聊天不再提示，避免刷屏。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.status != GameRoundStatus.ACTIVE:
                return None
            is_riddle = round_obj.game_type == GameType.RIDDLE
            if is_riddle and not could_be_answer(text):
                return None

            if self.clock() >= round_obj.expires_at:
                await self._settle_timeout_locked(round_obj)
                return None

            cfg = await self._resolve_round_config(round_obj)
            # 若禁止管理员参与，静默忽略管理员群聊消息，避免管理员正常发言误触抢答或空奖终结
            if self._is_admin_blocked(user_id, cfg):
                return None

            state = parse_json_dict(round_obj.state_json)
            max_attempts = max(1, int(state.get("max_attempts", 5)))
            attempts: dict[str, int] = state.setdefault("attempts", {})
            used = int(attempts.get(str(user_id), 0))
            if used > max_attempts:
                return None
            attempts[str(user_id)] = used + 1
            is_right = used < max_attempts and (
                is_riddle_answer(text, state["answers"])
                if is_riddle
                else is_quiz_answer_match(text, state.get("accepted_titles") or [])
            )
            if not is_right:
                round_obj.state_json = json.dumps(state, ensure_ascii=False)
                await self.game_repo.save_round(round_obj)
                if used < max_attempts:
                    return None
                return (
                    f"你本局的 {max_attempts} 次作答机会已用完，把机会留给其他群友吧！"
                )

            # 第一个答对的人立即锁定胜局并发奖
            state["winner_user_id"] = user_id
            state["winner_name"] = username or str(user_id)
            ok_elig, reason = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=user_id, cfg=cfg
            )
            if ok_elig:
                granted, award = await self._grant_and_record_award(
                    round_obj=round_obj,
                    user_id=user_id,
                    rank=1,
                    tier="grand",
                    cfg=cfg,
                )
                if not granted.granted or award is None:
                    state["winner_no_reward_note"] = (
                        f"（{self._format_ungranted_hint(granted).rstrip('。')}）"
                    )
            else:
                state["winner_no_reward_note"] = f"（{reason}）"

            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)
            await self._finalize_round_locked(
                round_obj, status=GameRoundStatus.SETTLED, ended_reason="已有胜者"
            )
            return None

    async def advance_stage(self, round_id: int, target_stage: int) -> None:
        """放出下一条线索。

        竞猜第 2 阶段为较清晰的剧照、简介与演职员，第 3 阶段为片名的字数与首字；
        脑筋急转弯只有第 2 阶段，为答案的字数与首字。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.status != GameRoundStatus.ACTIVE:
                return
            state = parse_json_dict(round_obj.state_json)
            current_stage = int(state.get("stage", 1))
            if target_stage <= current_stage:
                return
            state["stage"] = target_stage
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

            text, buttons = self._render_card(round_obj, state, [])
            image = await self._render_card_image(round_obj, state)
            if self._is_card_buried(NEARBY_MESSAGES) and await self._resend_card(
                round_obj, text, buttons=buttons, file=image
            ):
                return
            # 第 3 阶段的图片与第 2 阶段相同，在原处更新时不必再次上传
            await self._send_or_edit_card(
                round_obj,
                text,
                buttons=buttons,
                file=image if target_stage == 2 else None,
                force=True,
            )

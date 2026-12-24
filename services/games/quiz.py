"""影视片库竞猜。"""

from __future__ import annotations

import asyncio
import json

from models.orm import (
    GameRoundStatus,
    GameType,
)
from services.games.common import (
    parse_json_dict,
)
from services.games.quiz_media import (
    is_quiz_answer_match,
    render_quiz_image,
)
from services.games.rounds import GameRounds


class QuizGame(GameRounds):
    """处理抢答与分阶段线索。"""

    async def _handle_quiz_guess(
        self,
        round_id: int,
        *,
        user_id: int,
        username: str,
        text: str,
    ) -> str | None:
        """处理「影视片库竞猜」同话题文字抢答：限猜次数，首位命中立即结榜并揭示清晰原图。

        Args:
            round_id: 当前进行中的影视片库竞猜游戏局 ID。
            user_id: 抢答的 Telegram 用户 ID。
            username: 抢答者展示名称。
            text: 群聊抢答文本。

        Returns:
            若用户达到本局最大猜测次数则返回 10 秒短提示文案；否则返回 ``None``。

        副作用：累加用户猜测次数并写库；首位命中时发放主奖、揭示清晰原图并强制结榜。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if (
                round_obj is None
                or round_obj.game_type != GameType.QUIZ
                or round_obj.status != GameRoundStatus.ACTIVE
            ):
                return None

            if self.clock() >= round_obj.expires_at:
                await self._settle_timeout_locked(round_obj)
                return None

            cfg = await self._resolve_round_config(round_obj)
            # 若禁止管理员参与，静默忽略管理员群聊消息，避免管理员正常发言误触猜片或空奖终结
            if self._is_admin_blocked(user_id, cfg):
                return None

            state = parse_json_dict(round_obj.state_json)
            max_attempts = max(1, int(state.get("max_attempts", 5)))
            attempts: dict[str, int] = state.setdefault("attempts", {})
            user_key = str(user_id)
            used = int(attempts.get(user_key, 0))
            if used >= max_attempts:
                return f"你本局的猜测次数（{max_attempts}/{max_attempts}）已用完，把机会留给其他群友吧！"

            attempts[user_key] = used + 1
            accepted_titles: list[str] = state.get("accepted_titles") or []
            if not is_quiz_answer_match(text, accepted_titles):
                round_obj.state_json = json.dumps(state, ensure_ascii=False)
                await self.game_repo.save_round(round_obj)
                return None

            # 首位猜中者立即锁定胜局并结算发奖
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

    async def advance_quiz_stage(self, round_id: int, target_stage: int) -> None:
        """推进「影视片库竞猜」阶段线索（第 2 阶段中度模糊图+简介/演职员，第 3 阶段字数首字提示）。"""
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if (
                round_obj is None
                or round_obj.game_type != GameType.QUIZ
                or round_obj.status != GameRoundStatus.ACTIVE
            ):
                return
            state = parse_json_dict(round_obj.state_json)
            current_stage = int(state.get("stage", 1))
            if target_stage <= current_stage:
                return
            state["stage"] = target_stage
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

            text, buttons = self._render_quiz_card(round_obj, state, [])
            raw_img = self.drop_state.quiz_images.get(round_obj.id)
            file_obj = (
                await asyncio.to_thread(
                    render_quiz_image,
                    raw_img,
                    blur_radius=7.0,
                    filename=f"quiz_stage{target_stage}.jpg",
                )
                if raw_img and target_stage == 2
                else None
            )
            await self._send_or_edit_card(
                round_obj, text, buttons=buttons, file=file_obj, force=True
            )

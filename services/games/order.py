"""影视排序：按上映年份从早到晚排列几部影视。"""

from __future__ import annotations

import json
from typing import Any

from models.orm import GameRoundStatus, GameType
from services.games.common import parse_json_dict
from services.games.posters import to_data_url
from services.games.puzzle import PuzzleGames


class OrderGame(PuzzleGames):
    """提供题目并校验小程序提交的顺序。"""

    async def get_order_view(
        self, round_id: int, user_id: int
    ) -> dict[str, Any] | None:
        """页面上显示的题目与结果；年份和正确顺序只在结束后，或本人排对后给出。

        Returns:
            找不到这一局时为 ``None``。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.game_type != GameType.ORDER:
                return None
            now = self.clock()
            await self._expire_if_past_deadline_locked(round_obj, now)
            state = parse_json_dict(round_obj.state_json)
            await self._note_first_view_locked(round_obj, state, user_id, now)
            view = await self._build_round_view(
                round_obj, user_id, now, state["winner_names"]
            )
            is_revealed = (
                view["already_won"] or round_obj.status != GameRoundStatus.ACTIVE
            )
            posters = self.drop_state.posters.get(round_obj.id, [])
            used = state["attempts"].get(str(user_id), 0)
            return {
                **view,
                "max_winners": state["max_winners"],
                "attempts_left": max(0, state["max_attempts"] - used),
                "films": [
                    {
                        "title": film["title"],
                        "kind": film["kind"],
                        "year": film["year"] if is_revealed else None,
                        "poster": to_data_url(posters[index]) if posters else None,
                    }
                    for index, film in enumerate(state["films"])
                ],
                "answer": state["answer"] if is_revealed else None,
            }

    async def submit_order(
        self, *, round_id: int, user_id: int, username: str, order: list[int]
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """校验提交的顺序，按先后给前几名发奖。

        Args:
            round_id: 哪一局。
            user_id: 提交的人。
            username: 展示名称。
            order: 从最早到最晚，各部影视在题目中的位置。

        Returns:
            是否获奖、展示给本人的消息，以及获奖时的名次、用时与奖励。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.game_type != GameType.ORDER:
                return False, "没有找到这一局影视排序。", None
            now = self.clock()
            if (
                await self._expire_if_past_deadline_locked(round_obj, now)
                or round_obj.status != GameRoundStatus.ACTIVE
            ):
                return False, "本局已经结束，下次要快一点哦！", None

            state = parse_json_dict(round_obj.state_json)
            if sorted(order) != list(range(len(state["films"]))):
                return False, "请把每一部都排好再提交。", None
            cfg = await self._resolve_round_config(round_obj)
            ok_elig, reason = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=user_id, cfg=cfg
            )
            if not ok_elig:
                return False, reason, None
            elapsed = self._measure_solve_seconds(round_obj, state, user_id, now)
            if elapsed < state["min_solve_seconds"]:
                return (
                    False,
                    f"提交得太快了，打开题目 {state['min_solve_seconds']} 秒后才能提交，这次不占用次数。",
                    None,
                )

            used = state["attempts"].get(str(user_id), 0)
            if used >= state["max_attempts"]:
                return False, "你本局的提交次数已用完。", None
            if order != state["answer"]:
                state["attempts"][str(user_id)] = used + 1
                round_obj.state_json = json.dumps(state, ensure_ascii=False)
                await self.game_repo.save_round(round_obj)
                left = state["max_attempts"] - used - 1
                hint = f"还可以提交 {left} 次。" if left else "提交次数已用完。"
                return False, f"顺序不对，{hint}", None
            return await self._award_solver_locked(
                round_obj, user_id=user_id, username=username, elapsed=elapsed, cfg=cfg
            )

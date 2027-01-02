"""数独。"""

from __future__ import annotations

from typing import Any

from core.config import get_settings
from models.orm import (
    GameRoundStatus,
    GameType,
)
from services.games.common import (
    parse_json_dict,
)
from services.games.puzzle import PuzzleGames
from services.games.sudoku_puzzle import (
    SUDOKU_DIFFICULTY_LABELS,
    validate_sudoku_submission,
)


class SudokuGame(PuzzleGames):
    """提供题面并校验小程序提交的答案。"""

    async def get_current_sudoku_round_view(
        self, user_id: int
    ) -> dict[str, Any] | None:
        """获取当前主群正在进行的数独游戏局 Mini App 视图（无进行中数独局时返回 ``None``）。

        Args:
            user_id: 打开 Mini App 的 Telegram 用户 ID。

        Returns:
            脱敏数独视图字典（绝不含 ``solution``）；无进行中数独局时返回 ``None``。

        副作用：委托 ``get_sudoku_round_view``，可能触发超时结榜并首次落库记录 ``first_viewed_at``。
        """
        chat_id = int(get_settings().telegram_chat_id)
        active = await self.game_repo.get_active_round(chat_id)
        if active is None or active.game_type != GameType.SUDOKU:
            return None
        return await self.get_sudoku_round_view(active.id, user_id)

    async def get_sudoku_round_view(
        self, round_id: int, user_id: int
    ) -> dict[str, Any] | None:
        """获取指定数独游戏局面向 Mini App 的脱敏视图（严格不暴露 ``solution``）。

        Args:
            round_id: 目标数独游戏局 ID。
            user_id: 打开题面的 Telegram 用户 ID。

        Returns:
            包含盘面、倒计时、获奖榜单与个人领奖状态的脱敏字典；未找到或非数独局时返回 ``None``。

        副作用：若游戏局已过截止时间会立即触发超时结榜并编辑主群卡片；若用户首次打开进行中局，
        会向 ``state_json`` 写入并持久化 ``first_viewed_at[user_id]`` 作为防秒解计时起点。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.game_type != GameType.SUDOKU:
                return None
            now = self.clock()
            await self._expire_if_past_deadline_locked(round_obj, now)
            state = parse_json_dict(round_obj.state_json)
            await self._note_first_view_locked(round_obj, state, user_id, now)
            diff = str(state.get("difficulty") or "easy")
            return {
                **await self._build_round_view(
                    round_obj, user_id, now, state.get("winner_names") or {}
                ),
                "difficulty": diff,
                "difficulty_label": SUDOKU_DIFFICULTY_LABELS.get(diff, diff),
                "puzzle": str(state.get("puzzle") or ""),
                "max_winners": max(1, int(state.get("max_winners", 3))),
            }

    async def submit_sudoku_solution(
        self,
        *,
        round_id: int,
        user_id: int,
        username: str,
        grid: str,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """校验 Mini App 提交的 81 格数独终盘并按前 N 名梯度发奖。

        Args:
            round_id: 目标数独游戏局 ID。
            user_id: 提交解答的 Telegram 用户 ID。
            username: 用于主群与榜单展示的用户名称。
            grid: 81 位长度的数字字符串（``1``..``9``）。

        Returns:
            ``(success, message, result_dict | None)``；失败时 ``result_dict`` 为 ``None``。

        副作用：按第 1/2/3 名梯度发放奖励、记录耗时与名次、节流更新主群榜单并在满员时封盘。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.game_type != GameType.SUDOKU:
                return False, "未找到对应的数独挑战局。", None
            if round_obj.status != GameRoundStatus.ACTIVE:
                return False, "该数独挑战局已结束。", None

            now = self.clock()
            if await self._expire_if_past_deadline_locked(round_obj, now):
                return False, "很遗憾，该数独挑战局已超时截止。", None

            state = parse_json_dict(round_obj.state_json)
            puzzle = str(state.get("puzzle") or "")
            valid, err_msg = validate_sudoku_submission(puzzle, grid)
            if not valid:
                return False, err_msg, None

            cfg = await self._resolve_round_config(round_obj)
            ok_elig, reason = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=user_id, cfg=cfg
            )
            if not ok_elig:
                return False, reason, None

            # 防脚本秒解
            min_solve = max(1, int(state.get("min_solve_seconds", 8)))
            elapsed = self._measure_solve_seconds(round_obj, state, user_id, now)
            if elapsed < float(min_solve):
                return (
                    False,
                    f"解题耗时异常（低于 {min_solve} 秒），本次提交已被风控拦截。",
                    None,
                )
            return await self._award_solver_locked(
                round_obj, user_id=user_id, username=username, elapsed=elapsed, cfg=cfg
            )

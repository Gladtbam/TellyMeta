"""数独。"""

from __future__ import annotations

import contextlib
import json
from datetime import datetime
from typing import Any

from core.config import get_settings
from core.time_utils import to_utc
from models.orm import (
    GameAwardClaimStatus,
    GameRound,
    GameRoundStatus,
    GameType,
)
from services.games.common import (
    RewardTier,
    parse_json_dict,
)
from services.games.rounds import GameRounds
from services.games.sudoku_puzzle import (
    SUDOKU_DIFFICULTY_LABELS,
    validate_sudoku_submission,
)


class SudokuGame(GameRounds):
    """提供题面并校验小程序提交的答案。"""

    async def _expire_sudoku_if_past_deadline_locked(
        self, round_obj: GameRound, now: datetime
    ) -> bool:
        """在持锁状态下检查数独局是否已过截止时间，若超时则立即结榜并返回 ``True``。"""
        if round_obj.status != GameRoundStatus.ACTIVE or now < round_obj.expires_at:
            return False
        await self._settle_timeout_locked(round_obj)
        return True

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
            state = parse_json_dict(round_obj.state_json)
            if (
                not await self._expire_sudoku_if_past_deadline_locked(round_obj, now)
                and round_obj.status == GameRoundStatus.ACTIVE
            ):
                first_viewed: dict[str, str] = state.setdefault("first_viewed_at", {})
                if str(user_id) not in first_viewed:
                    first_viewed[str(user_id)] = now.isoformat()
                    round_obj.state_json = json.dumps(state, ensure_ascii=False)
                    await self.game_repo.save_round(round_obj)

            awards = await self.game_repo.list_awards_for_round(round_obj.id)
            names: dict[str, str] = state.get("winner_names") or {}
            remaining_seconds = max(
                0, int((round_obj.expires_at - now).total_seconds())
            )
            if round_obj.status != GameRoundStatus.ACTIVE:
                remaining_seconds = 0

            winners = [
                {
                    "rank": a.rank,
                    "user_id": a.user_id,
                    "user_name": names.get(str(a.user_id)) or str(a.user_id),
                    "elapsed_seconds": a.elapsed_seconds,
                    "reward_summary": a.reward_summary,
                }
                for a in awards
            ]
            my_award = next((a for a in awards if a.user_id == user_id), None)
            diff = str(state.get("difficulty") or "easy")
            return {
                "round_id": round_obj.id,
                "status": round_obj.status,
                "difficulty": diff,
                "difficulty_label": SUDOKU_DIFFICULTY_LABELS.get(diff, diff),
                "puzzle": str(state.get("puzzle") or ""),
                "remaining_seconds": remaining_seconds,
                "max_winners": max(1, int(state.get("max_winners", 3))),
                "already_won": my_award is not None,
                "my_reward_summary": my_award.reward_summary if my_award else None,
                "my_pending_claim": (
                    my_award.claim_status == GameAwardClaimStatus.PENDING_CLAIM
                    if my_award
                    else False
                ),
                "winners": winners,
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
            if await self._expire_sudoku_if_past_deadline_locked(round_obj, now):
                return False, "很遗憾，该数独挑战局已超时截止。", None

            state = parse_json_dict(round_obj.state_json)
            puzzle = str(state.get("puzzle") or "")
            valid, err_msg = validate_sudoku_submission(puzzle, grid)
            if not valid:
                return False, err_msg, None

            max_winners = max(1, int(state.get("max_winners", 3)))
            awards = await self.game_repo.list_awards_for_round(round_obj.id)
            if len(awards) >= max_winners:
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="名额已满",
                )
                return False, "手慢了一步，本局数独获奖名额已满！", None

            cfg = await self._resolve_round_config(round_obj)

            ok_elig, reason = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=user_id, cfg=cfg
            )
            if not ok_elig:
                return False, reason, None

            # 防脚本秒解：基于首次进入题面时间（未拉题则回退开局时间）校验最低合理耗时
            min_solve = max(1, int(state.get("min_solve_seconds", 8)))
            first_viewed_map: dict[str, str] = state.get("first_viewed_at") or {}
            ref_start = round_obj.started_at
            raw_viewed = first_viewed_map.get(str(user_id))
            if raw_viewed:
                with contextlib.suppress(ValueError):
                    ref_start = to_utc(datetime.fromisoformat(raw_viewed))
            elapsed = max(0.0, (now - ref_start).total_seconds())
            if elapsed < float(min_solve):
                return (
                    False,
                    f"解题耗时异常（低于 {min_solve} 秒），本次提交已被风控拦截。",
                    None,
                )

            rank = len(awards) + 1
            # 第 1 名高档、第 2 名标准档、第 3 名及以后次级档，形成真实名次梯度
            if rank == 1:
                tier: RewardTier = "grand"
            elif rank == 2:
                tier = "standard"
            else:
                tier = "bronze"
            granted, award = await self._grant_and_record_award(
                round_obj=round_obj,
                user_id=user_id,
                rank=rank,
                tier=tier,
                cfg=cfg,
                elapsed_seconds=round(elapsed, 1),
            )
            if not granted.granted or award is None:
                return False, self._format_ungranted_hint(granted), None

            winner_names: dict[str, str] = state.setdefault("winner_names", {})
            winner_names[str(user_id)] = username or str(user_id)
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

            updated_awards = await self.game_repo.list_awards_for_round(round_obj.id)
            if len(updated_awards) >= max_winners:
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="名额已满",
                )
            else:
                text, buttons = self._render_sudoku_card(
                    round_obj, state, updated_awards
                )
                # 若本次产生待私聊补领的激活码，跳过 1.5s 编辑节流确保补领按钮立即挂载到主群卡片
                await self._send_or_edit_card(
                    round_obj,
                    text,
                    buttons=buttons,
                    force=(award.claim_status == GameAwardClaimStatus.PENDING_CLAIM),
                )

            pending_claim = award.claim_status == GameAwardClaimStatus.PENDING_CLAIM
            msg = (
                f"🎉 恭喜第 {rank} 名通关！获得 {granted.summary_text}，但私聊未送达，请先向 Bot 发送 /start 后在主群卡片点击补领按钮。"
                if pending_claim
                else f"🎉 恭喜第 {rank} 名通关（用时 {elapsed:.1f} 秒）！获得：{granted.summary_text}！"
            )
            return (
                True,
                msg,
                {
                    "rank": rank,
                    "elapsed_seconds": round(elapsed, 1),
                    "reward_summary": granted.summary_text,
                    "pending_claim": pending_claim,
                },
            )

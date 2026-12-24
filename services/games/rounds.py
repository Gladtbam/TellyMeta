"""单局小游戏的定时、收尾与超时结算。"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import datetime, timedelta
from typing import Any

from loguru import logger

from core.config import get_settings
from models.orm import (
    GameRound,
    GameRoundStatus,
    GameType,
)
from services.games.cards import GameCards
from services.games.common import (
    GAME_TYPE_LABELS,
    RewardTier,
    game_stage_job_id,
    game_timeout_job_id,
    parse_json_dict,
    remove_game_round_jobs,
)
from services.games.quiz_media import (
    render_quiz_image,
)

# 各玩法超时结算时「有人获奖 / 无人获奖」对应的结束原因文案
_TIMEOUT_REASONS: dict[GameType, tuple[str, str]] = {
    GameType.CHEST: ("时间到", "无人领取已结束"),
    GameType.QUIZ: ("时间到", "时间到，无人猜中"),
    GameType.SUDOKU: ("时间到，结榜公布", "时间到，无人解出"),
}


class GameRounds(GameCards):
    """各玩法共用的单局生命周期。"""

    def _schedule_memory_date_job(
        self,
        *,
        job_id: str,
        run_date: datetime,
        func: str,
        args: list[Any],
    ) -> None:
        """向 APScheduler 内存 JobStore 登记单次定时任务（兼容不支持 jobstore 的测试替身）。"""
        scheduler = getattr(getattr(self.app, "state", None), "scheduler", None)
        if scheduler is None:
            return
        try:
            scheduler.add_job(
                func,
                "date",
                run_date=run_date,
                args=args,
                id=job_id,
                replace_existing=True,
                jobstore="memory",
                misfire_grace_time=None,
            )
        except Exception:  # pylint: disable=broad-exception-caught
            with contextlib.suppress(Exception):
                scheduler.add_job(
                    func,
                    "date",
                    run_date=run_date,
                    args=args,
                    id=job_id,
                    replace_existing=True,
                    misfire_grace_time=None,
                )

    def _schedule_timeout_job(self, round_obj: GameRound) -> None:
        """向 APScheduler 内存 JobStore 登记单局超时结算任务。"""
        self._schedule_memory_date_job(
            job_id=game_timeout_job_id(round_obj.id),
            run_date=round_obj.expires_at,
            func="jobs.games:run_game_round_timeout",
            args=[self.app, round_obj.id],
        )

    def _schedule_quiz_stage_jobs(
        self, round_obj: GameRound, duration_seconds: int
    ) -> None:
        """为影视片库竞猜登记第 2、3 阶段渐进线索定时任务（挂载在内存 JobStore）。"""
        stage2_offset = max(10, min(40, duration_seconds // 3))
        stage3_offset = max(stage2_offset + 10, min(80, (duration_seconds * 2) // 3))
        if stage3_offset >= duration_seconds:
            return
        for stage, offset in ((2, stage2_offset), (3, stage3_offset)):
            self._schedule_memory_date_job(
                job_id=game_stage_job_id(round_obj.id, stage),
                run_date=round_obj.started_at + timedelta(seconds=offset),
                func="jobs.games:run_game_quiz_stage",
                args=[self.app, round_obj.id, stage],
            )

    def _clear_round_runtime(self, round_id: int) -> bytes | None:
        """移除游戏局的定时任务与内存标记，返回其缓存的竞猜原图（如有）。"""
        scheduler = getattr(getattr(self.app, "state", None), "scheduler", None)
        remove_game_round_jobs(scheduler, round_id)
        self.drop_state.has_active_round = False
        self.drop_state.last_card_edit_at.pop(round_id, None)
        return self.drop_state.quiz_images.pop(round_id, None)

    async def _finalize_round_locked(
        self,
        round_obj: GameRound,
        *,
        status: GameRoundStatus,
        ended_reason: str,
    ) -> None:
        """在持有互斥锁的前提下完成单局收口、取消定时器、清除活跃标记并强制更新主群结榜卡。

        Args:
            round_obj: 待收口的游戏局 ORM 对象。
            status: 终态枚举（``SETTLED`` / ``EXPIRED`` / ``CANCELLED``）。
            ended_reason: 展示在结榜卡片标题中的结束原因文案。

        副作用：持久化游戏局终态与结束时间、移除 APScheduler 内存任务、清空活跃局标记与图片缓存，
        并强制原地更新主群卡片（含可选补领按钮或清除按钮）。
        """
        now = self.clock()
        round_obj.status = status.value
        round_obj.ended_at = now
        await self.game_repo.save_round(round_obj)

        raw_quiz_img = self._clear_round_runtime(round_obj.id)
        self.drop_state.last_round_ended_at = now

        state = parse_json_dict(round_obj.state_json)
        awards = await self.game_repo.list_awards_for_round(round_obj.id)
        text: str | None = None
        buttons: list[list[Any]] | None = None
        file_obj: Any = None
        if round_obj.game_type == GameType.CHEST:
            text, buttons = self._render_chest_card(
                round_obj, state, awards, ended_reason=ended_reason
            )
        elif round_obj.game_type == GameType.QUIZ:
            text, buttons = self._render_quiz_card(
                round_obj, state, awards, ended_reason=ended_reason
            )
            if raw_quiz_img:
                file_obj = await asyncio.to_thread(
                    render_quiz_image,
                    raw_quiz_img,
                    blur_radius=0.0,
                    filename="quiz_reveal.jpg",
                )
        elif round_obj.game_type == GameType.BOMB:
            text, buttons = self._render_bomb_card(
                round_obj, state, awards, ended_reason=ended_reason
            )
        elif round_obj.game_type == GameType.SUDOKU:
            text, buttons = self._render_sudoku_card(
                round_obj, state, awards, ended_reason=ended_reason
            )

        if text is not None:
            await self._send_or_edit_card(
                round_obj,
                text,
                buttons=buttons,
                clear_buttons=(buttons is None),
                file=file_obj,
                force=True,
            )

    async def _abort_unsent_round_locked(self, round_obj: GameRound) -> None:
        """取消主群卡片未能发出的游戏局，仅清理状态与定时任务，不再尝试编辑卡片。"""
        round_obj.status = GameRoundStatus.CANCELLED.value
        round_obj.ended_at = self.clock()
        await self.game_repo.save_round(round_obj)
        self._clear_round_runtime(round_obj.id)

    async def _grant_bomb_winners(
        self,
        *,
        round_obj: GameRound,
        state: dict[str, Any],
        cfg: dict[str, Any],
        winner_user_id: int | None,
        winner_tier: RewardTier,
        include_participation: bool,
        excluded_user_ids: set[int],
    ) -> None:
        """为数字炸弹主奖得主与可选安全参与者依次按资格与每日上限发奖，并记录空奖池提示名单。

        Args:
            round_obj: 当前结算的数字炸弹游戏局对象。
            state: 游戏局内存状态字典（含安全参与者列表与名称快照）。
            cfg: 本局生效的游戏配置字典。
            winner_user_id: 主奖得主 Telegram 用户 ID（可能为 ``None``）。
            winner_tier: 主奖奖励档位。
            include_participation: 是否向其余安全参与者发放轻量参与奖。
            excluded_user_ids: 需排除发奖的用户 ID 集合（例如踩雷者）。

        副作用：发放奖励并写入获奖记录；若有符合资格但个体奖池为空的用户，写回
        ``state["empty_pool_user_ids"]`` 供结榜卡片展示友好提示且不消耗每日获奖次数。
        """
        empty_pool_user_ids: list[int] = []
        upstream_error_user_ids: list[int] = []
        if winner_user_id is not None:
            ok_elig, _ = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=winner_user_id, cfg=cfg
            )
            if ok_elig:
                granted, award = await self._grant_and_record_award(
                    round_obj=round_obj,
                    user_id=winner_user_id,
                    rank=1,
                    tier=winner_tier,
                    cfg=cfg,
                )
                if not granted.granted or award is None:
                    if granted.upstream_error:
                        upstream_error_user_ids.append(winner_user_id)
                    else:
                        empty_pool_user_ids.append(winner_user_id)

        if include_participation:
            rank = 2
            for uid in state.get("safe_participant_ids") or []:
                if uid == winner_user_id or uid in excluded_user_ids:
                    continue
                ok_elig, _ = await self._check_user_award_eligibility(
                    round_obj=round_obj, user_id=uid, cfg=cfg
                )
                if not ok_elig:
                    continue
                granted, award = await self._grant_and_record_award(
                    round_obj=round_obj,
                    user_id=uid,
                    rank=rank,
                    tier="participation",
                    cfg=cfg,
                )
                if not granted.granted or award is None:
                    target_list = (
                        upstream_error_user_ids
                        if granted.upstream_error
                        else empty_pool_user_ids
                    )
                    if uid not in target_list:
                        target_list.append(uid)
                elif granted.granted and award is not None:
                    rank += 1

        if empty_pool_user_ids or upstream_error_user_ids:
            if empty_pool_user_ids:
                state["empty_pool_user_ids"] = empty_pool_user_ids
            if upstream_error_user_ids:
                state["upstream_error_user_ids"] = upstream_error_user_ids
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

    async def _settle_bomb_timeout_locked(self, round_obj: GameRound) -> None:
        """在持锁状态下结算数字炸弹超时：安全报数 >= 2 给最后安全者发奖，否则流局。"""
        state = parse_json_dict(round_obj.state_json)
        safe_count = int(state.get("safe_count", 0))
        last_guesser_id = state.get("last_guesser_id")
        cfg = await self._resolve_round_config(round_obj)

        if safe_count >= 2 and isinstance(last_guesser_id, int):
            await self._grant_bomb_winners(
                round_obj=round_obj,
                state=state,
                cfg=cfg,
                winner_user_id=last_guesser_id,
                winner_tier="standard",
                include_participation=False,
                excluded_user_ids=set(),
            )
            await self._finalize_round_locked(
                round_obj,
                status=GameRoundStatus.SETTLED,
                ended_reason="时间到，最后安全者胜出",
            )
        else:
            await self._finalize_round_locked(
                round_obj,
                status=GameRoundStatus.EXPIRED,
                ended_reason="时间到，本局流局",
            )

    async def _settle_timeout_locked(self, round_obj: GameRound) -> None:
        """在持锁状态下按玩法规则结算已到截止时间的游戏局。"""
        if round_obj.game_type == GameType.BOMB:
            await self._settle_bomb_timeout_locked(round_obj)
            return
        awards = await self.game_repo.list_awards_for_round(round_obj.id)
        settled_reason, expired_reason = _TIMEOUT_REASONS[GameType(round_obj.game_type)]
        await self._finalize_round_locked(
            round_obj,
            status=GameRoundStatus.SETTLED if awards else GameRoundStatus.EXPIRED,
            ended_reason=settled_reason if awards else expired_reason,
        )

    async def settle_or_expire_round(self, round_id: int) -> None:
        """单局超时回调：若仍处于进行中状态则按玩法规则自动结算或流局。"""
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.status != GameRoundStatus.ACTIVE:
                return
            await self._settle_timeout_locked(round_obj)

    async def cancel_active_round(self, cancelled_by_user_id: int) -> tuple[bool, str]:
        """管理员强制中止当前进行中的游戏局并清理按钮与定时任务。

        Args:
            cancelled_by_user_id: 发起 ``/drop cancel`` 的管理员 Telegram 用户 ID。

        Returns:
            ``(cancelled, message)`` 二元组；当前无进行中局时返回 ``(False, 提示文案)``。

        副作用：将活跃游戏局置为 ``cancelled`` 终态、移除定时任务并强制回写主群卡片清除按钮。
        """
        chat_id = int(get_settings().telegram_chat_id)
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_active_round(chat_id)
            if round_obj is None:
                return False, "当前没有进行中的游戏局。"
            title = GAME_TYPE_LABELS.get(round_obj.game_type, round_obj.game_type)
            await self._finalize_round_locked(
                round_obj,
                status=GameRoundStatus.CANCELLED,
                ended_reason="已被管理员取消",
            )
            logger.info(
                "管理员 {} 强制取消游戏局 id={}, type={}",
                cancelled_by_user_id,
                round_obj.id,
                round_obj.game_type,
            )
            return True, f"已中止当前游戏局（{title}）。"

    async def recover_active_rounds(self) -> int:
        """启动恢复扫描：将重启前遗留的进行中游戏局统一安全收口并回写群卡片。"""
        now = self.clock()
        recovered = 0
        async with self.drop_state.round_lock:
            active_rounds = await self.game_repo.list_all_active_rounds()
            for round_obj in active_rounds:
                is_past_expiry = now >= round_obj.expires_at
                target_status = (
                    GameRoundStatus.EXPIRED
                    if is_past_expiry
                    else GameRoundStatus.CANCELLED
                )
                ended_reason = (
                    "已超时结束" if is_past_expiry else "服务重启，本局已自动结束"
                )
                await self._finalize_round_locked(
                    round_obj,
                    status=target_status,
                    ended_reason=ended_reason,
                )
                recovered += 1
        return recovered

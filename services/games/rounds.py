"""单局小游戏的定时、收尾与超时结算。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from loguru import logger

from core.config import get_settings
from core.job_store import schedule_once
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
    rank_tier,
    remove_game_round_jobs,
)
from services.games.memory_rules import rank_results
from services.games.quiz_media import (
    render_quiz_image,
)

# 各玩法超时结算时「有人获奖 / 无人获奖」对应的结束原因文案
_TIMEOUT_REASONS: dict[GameType, tuple[str, str]] = {
    GameType.CHEST: ("时间到", "无人领取已结束"),
    GameType.QUIZ: ("时间到", "时间到，无人猜中"),
    GameType.SUDOKU: ("时间到，结榜公布", "时间到，无人解出"),
    GameType.BOSS: ("已打倒", "时间到，Boss 逃走了"),
    GameType.RIDDLE: ("时间到", "时间到，无人答对"),
    GameType.ORDER: ("时间到", "时间到，无人排对"),
    GameType.MEMORY: ("时间到，公布名次", "时间到"),
}

# 公布线索与结果时，卡片下面的新消息超过这个数就发到底部，否则在原处更新
NEARBY_MESSAGES = 3


class GameRounds(GameCards):
    """各玩法共用的单局生命周期。"""

    def _schedule_timeout_job(self, round_obj: GameRound) -> None:
        """向 APScheduler 内存 JobStore 登记单局超时结算任务。"""
        schedule_once(
            self.app,
            game_timeout_job_id(round_obj.id),
            "jobs.games:run_game_round_timeout",
            round_obj.expires_at,
            round_obj.id,
        )

    def _schedule_stage_jobs(self, round_obj: GameRound, duration_seconds: int) -> None:
        """为有线索的玩法登记公布线索的时间；限时太短时不再给线索。"""
        if round_obj.game_type == GameType.RIDDLE:
            offsets = [duration_seconds // 2]
        elif round_obj.game_type == GameType.QUIZ:
            stage2 = max(10, min(40, duration_seconds // 3))
            stage3 = max(stage2 + 10, min(80, (duration_seconds * 2) // 3))
            offsets = [stage2, stage3] if stage3 < duration_seconds else []
        else:
            offsets = []
        for stage, offset in enumerate(offsets, start=2):
            schedule_once(
                self.app,
                game_stage_job_id(round_obj.id, stage),
                "jobs.games:run_game_stage",
                round_obj.started_at + timedelta(seconds=offset),
                round_obj.id,
                stage,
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
        """在持有互斥锁的前提下完成单局收口、取消定时器、清除活跃标记并在主群公布结果。

        Args:
            round_obj: 待收口的游戏局 ORM 对象。
            status: 终态枚举（``SETTLED`` / ``EXPIRED`` / ``CANCELLED``）。
            ended_reason: 展示在结榜卡片标题中的结束原因文案。

        副作用：持久化游戏局终态与结束时间、移除 APScheduler 内存任务、清空活跃局标记与图片缓存，
        并更新主群卡片（含可选补领按钮或清除按钮）；卡片已被聊天刷走时，改为发到底部。
        """
        now = self.clock()
        round_obj.status = status.value
        round_obj.ended_at = now
        await self.game_repo.save_round(round_obj)

        is_buried = self._is_card_buried(NEARBY_MESSAGES)
        raw_quiz_img = self._clear_round_runtime(round_obj.id)
        self.drop_state.last_round_ended_at = now

        state = parse_json_dict(round_obj.state_json)
        awards = await self.game_repo.list_awards_for_round(round_obj.id)
        text, buttons = self._render_card(
            round_obj, state, awards, ended_reason=ended_reason
        )
        file_obj: Any = None
        if raw_quiz_img:
            file_obj = await asyncio.to_thread(
                render_quiz_image,
                raw_quiz_img,
                blur_radius=0.0,
                filename="quiz_reveal.jpg",
            )
        if is_buried and await self._resend_card(
            round_obj,
            text,
            buttons=buttons,
            file=file_obj or await self._render_card_image(round_obj, state),
        ):
            return
        await self._send_or_edit_card(
            round_obj,
            text,
            buttons=buttons,
            clear_buttons=(buttons is None),
            file=file_obj,
            force=True,
        )

    async def move_card_down(self) -> None:
        """进行中的卡片被聊天刷走时，把它移到群聊底部。"""
        async with self.drop_state.round_lock:
            follow = self.config_repo.get_chat_drop_games_config()[
                "card_follow_messages"
            ]
            round_obj = await self.game_repo.get_active_round(
                int(get_settings().telegram_chat_id)
            )
            # 等待期间可能已经结束，或刚因新线索移动过
            if (
                round_obj is None
                or round_obj.message_id is None
                or self.clock() >= round_obj.expires_at
                or not self._is_card_buried(follow - 1)
            ):
                return
            state = parse_json_dict(round_obj.state_json)
            awards = await self.game_repo.list_awards_for_round(round_obj.id)
            text, buttons = self._render_card(round_obj, state, awards)
            await self._resend_card(
                round_obj,
                text,
                buttons=buttons,
                file=await self._render_card_image(round_obj, state),
            )

    async def refresh_card(self) -> None:
        """把进行中的卡片更新为当前进度。"""
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_active_round(
                int(get_settings().telegram_chat_id)
            )
            if round_obj is None or round_obj.message_id is None:
                return
            text, buttons = self._render_card(
                round_obj,
                parse_json_dict(round_obj.state_json),
                await self.game_repo.list_awards_for_round(round_obj.id),
            )
            await self._send_or_edit_card(round_obj, text, buttons=buttons, force=True)

    async def _abort_unsent_round_locked(self, round_obj: GameRound) -> None:
        """取消主群卡片未能发出的游戏局，仅清理状态与定时任务，不再尝试编辑卡片。"""
        round_obj.status = GameRoundStatus.CANCELLED.value
        round_obj.ended_at = self.clock()
        await self.game_repo.save_round(round_obj)
        self._clear_round_runtime(round_obj.id)

    async def _grant_winners(
        self,
        *,
        round_obj: GameRound,
        state: dict[str, Any],
        cfg: dict[str, Any],
        winners: Sequence[tuple[int, RewardTier]],
    ) -> None:
        """依次给一局的多名获胜者发奖，没能得到奖励的人记入状态，由结束时的卡片说明。

        Args:
            round_obj: 正在结算的一局。
            state: 这一局的状态。
            cfg: 开局时的设置。
            winners: 获胜者与档位；第一个为主奖，名次固定为 1。
        """
        missed: dict[str, list[int]] = {
            "limit_reached_user_ids": [],
            "empty_pool_user_ids": [],
            "upstream_error_user_ids": [],
        }
        next_rank = 2
        for index, (user_id, tier) in enumerate(winners):
            ok_elig, _ = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=user_id, cfg=cfg
            )
            if not ok_elig:
                missed["limit_reached_user_ids"].append(user_id)
                continue
            granted, award = await self._grant_and_record_award(
                round_obj=round_obj,
                user_id=user_id,
                rank=next_rank if index else 1,
                tier=tier,
                cfg=cfg,
            )
            if award is not None:
                next_rank += bool(index)
            elif granted.upstream_error:
                missed["upstream_error_user_ids"].append(user_id)
            else:
                missed["empty_pool_user_ids"].append(user_id)

        if any(missed.values()):
            state |= {key: user_ids for key, user_ids in missed.items() if user_ids}
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

    async def _settle_bomb_timeout_locked(self, round_obj: GameRound) -> None:
        """在持锁状态下结算数字炸弹超时：安全报数 >= 2 给最后安全者发奖，否则流局。"""
        state = parse_json_dict(round_obj.state_json)
        safe_count = int(state.get("safe_count", 0))
        last_guesser_id = state.get("last_guesser_id")
        cfg = await self._resolve_round_config(round_obj)

        if safe_count >= 2 and isinstance(last_guesser_id, int):
            await self._grant_winners(
                round_obj=round_obj,
                state=state,
                cfg=cfg,
                winners=[(last_guesser_id, "standard")],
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

    async def _grant_memory_winners(self, round_obj: GameRound) -> None:
        """翻牌在截止后按步数排名发奖；当天次数已满的人由下一名递补。"""
        state = parse_json_dict(round_obj.state_json)
        cfg = await self._resolve_round_config(round_obj)
        rank = 1
        for user_id in rank_results(state):
            if rank > state["max_winners"]:
                return
            ok_elig, _ = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=user_id, cfg=cfg
            )
            if not ok_elig:
                continue
            _, award = await self._grant_and_record_award(
                round_obj=round_obj,
                user_id=user_id,
                rank=rank,
                tier=rank_tier(rank),
                cfg=cfg,
                elapsed_seconds=state["results"][str(user_id)]["seconds"],
            )
            rank += award is not None

    async def _settle_timeout_locked(self, round_obj: GameRound) -> None:
        """在持锁状态下按玩法规则结算已到截止时间的游戏局。"""
        if round_obj.game_type == GameType.BOMB:
            await self._settle_bomb_timeout_locked(round_obj)
            return
        if round_obj.game_type == GameType.MEMORY:
            await self._grant_memory_winners(round_obj)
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
                if round_obj.game_type == GameType.MEMORY and parse_json_dict(
                    round_obj.state_json
                ).get("results"):
                    # 已有人翻完，按现有的成绩发奖，不让他们白玩
                    await self._settle_timeout_locked(round_obj)
                    recovered += 1
                    continue
                is_past_expiry = now >= round_obj.expires_at
                target_status = (
                    GameRoundStatus.EXPIRED
                    if is_past_expiry
                    else GameRoundStatus.CANCELLED
                )
                ended_reason = (
                    "已超时结束" if is_past_expiry else "BOT服务重启，本局已自动结束"
                )
                await self._finalize_round_locked(
                    round_obj,
                    status=target_status,
                    ended_reason=ended_reason,
                )
                recovered += 1
        return recovered

"""聊天掉落驱动的限时小游戏。"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Literal

from loguru import logger

from core.config import get_settings
from models.orm import (
    GameRound,
    GameType,
)
from repositories.config_repo import ConfigRepository
from services.behavior_watch import get_behavior_watch
from services.games.bomb import BombGame
from services.games.chest import ChestGame
from services.games.common import (
    GAME_TYPE_LABELS,
    is_sudoku_webapp_configured,
    parse_json_dict,
)
from services.games.quiz import QuizGame
from services.games.quiz_media import (
    RECENT_QUIZ_LIMIT,
    build_title_mask_hint,
    mask_overview,
    pick_quiz_media_candidate,
)
from services.games.sudoku import SudokuGame
from services.games.sudoku_puzzle import (
    generate_unique_sudoku,
    render_sudoku_preview_image,
)


class GameService(ChestGame, QuizGame, BombGame, SudokuGame):
    """聊天掉落驱动的限时小游戏统一编排服务。

    职责边界：
    - 管理单群单局互斥、话题作用域隔离、内存掉落计数与防刷屏过滤；
    - 统一调用 ``CommunityRewardService`` 执行四类真实资产资格过滤与发放，
      并遵守 ADR-0004（独立于积分总开关）与 ADR-0005（激活码脱敏 + 限时私聊补领）；
    - 为各玩法（开宝箱、影视片库竞猜、数字炸弹、数独）提供统一的开局、卡片节流编辑、
      超时结榜与启动恢复收口能力。
    """

    async def _prepare_round_payload(
        self,
        game_type: GameType,
        cfg: dict[str, Any],
    ) -> tuple[dict[str, Any], int, bytes | None] | None:
        """为指定玩法准备初始状态字典、超时秒数及可选初始图片字节；返回 ``None`` 表示需回退其他玩法。"""
        if game_type == GameType.CHEST:
            return (
                {
                    "total_slots": max(1, int(cfg["chest_slots"])),
                    "winner_names": {},
                },
                max(15, int(cfg["chest_duration_seconds"])),
                None,
            )
        if game_type == GameType.QUIZ:
            media_clients: dict[int, Any] = (
                getattr(getattr(self.app, "state", None), "media_clients", None) or {}
            )
            tmdb_client = getattr(getattr(self.app, "state", None), "tmdb_client", None)
            servers = await self.server_repo.get_all_enabled()
            recent = await self.game_repo.list_recent_states(
                GameType.QUIZ, RECENT_QUIZ_LIMIT
            )
            candidate = await pick_quiz_media_candidate(
                servers=servers,
                media_clients=media_clients,
                allowed_server_ids=cfg.get("quiz_server_ids") or [],
                tmdb_client=tmdb_client,
                recent_titles=[
                    parse_json_dict(state).get("accepted_titles") or []
                    for state in recent
                ],
            )
            if candidate is None:
                return None
            state: dict[str, Any] = {
                "server_id": candidate.server_id,
                "server_name": candidate.server_name,
                "item_id": candidate.item_id,
                "title": candidate.title,
                "original_title": candidate.original_title,
                "accepted_titles": candidate.accepted_titles,
                "media_type_label": candidate.media_type_label,
                "year": candidate.year,
                "genres": candidate.genres,
                "masked_overview": mask_overview(
                    candidate.overview, candidate.accepted_titles
                ),
                "people": candidate.people,
                "title_hint": build_title_mask_hint(candidate.title),
                "stage": 1,
                "max_attempts": max(1, int(cfg.get("quiz_max_attempts", 5))),
                "attempts": {},
            }
            return (
                state,
                max(30, int(cfg["quiz_duration_seconds"])),
                candidate.image_bytes,
            )
        if game_type == GameType.BOMB:
            max_num = max(10, int(cfg.get("bomb_max_number", 100)))
            bomb_num = self.randint_fn(1, max_num)
            return (
                {
                    "low": 1,
                    "high": max_num,
                    "bomb": bomb_num,
                    "safe_count": 0,
                    "last_guesser_id": None,
                    "safe_participant_ids": [],
                    "participant_names": {},
                    "recent_logs": [],
                    "participation_reward": bool(
                        cfg.get("bomb_participation_reward", True)
                    ),
                },
                max(20, int(cfg.get("bomb_duration_seconds", 120))),
                None,
            )
        if game_type == GameType.SUDOKU:
            if not is_sudoku_webapp_configured():
                return None
            difficulty = str(cfg.get("sudoku_difficulty") or "easy")
            generated = generate_unique_sudoku(difficulty=difficulty)
            preview = render_sudoku_preview_image(generated.puzzle)
            return (
                {
                    "puzzle": generated.puzzle,
                    "solution": generated.solution,
                    "difficulty": generated.difficulty,
                    "max_winners": max(1, int(cfg.get("sudoku_max_winners", 3))),
                    "min_solve_seconds": max(
                        1, int(cfg.get("sudoku_min_solve_seconds", 8))
                    ),
                    "winner_names": {},
                    "first_viewed_at": {},
                },
                max(60, int(cfg.get("sudoku_duration_seconds", 300))),
                preview.getvalue(),
            )
        return None

    async def start_round(
        self,
        requested_type: GameType | None,
        *,
        trigger_source: Literal["chat_drop", "manual"],
        topic_id: int | None,
        triggered_by_user_id: int | None,
    ) -> tuple[bool, str, GameRound | None]:
        """原子开启一局限时小游戏（支持指定玩法或按权重随机抽取加失败自动回退）。

        Args:
            requested_type: 指定玩法类型；为 ``None`` 时按后台权重随机抽取并支持准备失败自动回退。
            trigger_source: 触发来源（``"chat_drop"`` 聊天掉落或 ``"manual"`` 管理员手动）。
            topic_id: 投放的目标 Forum Topic ID（普通群为 ``None``）。
            triggered_by_user_id: 触发本次开局的 Telegram 用户或管理员 ID。

        Returns:
            ``(success, message, round_obj)`` 三元组；开局失败时 ``round_obj`` 为 ``None``。

        副作用：在互斥锁内创建 ``GameRound``、发送主群开局卡片、登记内存定时任务并置位活跃局标记。
        """
        settings = get_settings()
        chat_id = int(settings.telegram_chat_id)
        async with self.drop_state.round_lock:
            cfg = self.config_repo.get_chat_drop_games_config()
            if not cfg["enable_chat_drop_games"]:
                return False, "聊天掉落与限时小游戏功能未开启。", None

            existing = await self.game_repo.get_active_round(chat_id)
            if existing is not None and self.clock() >= existing.expires_at:
                # 超时任务丢失时自动补做结算，避免残留局永久阻塞新开局
                await self._settle_timeout_locked(existing)
                existing = None
            if existing is not None:
                self.drop_state.has_active_round = True
                title = GAME_TYPE_LABELS.get(existing.game_type, existing.game_type)
                return (
                    False,
                    f"当前已有进行中的游戏局（{title}），请等待结束后再开新局。",
                    None,
                )

            standard_options = self.build_reward_options(cfg, tier="standard")
            if not await self.reward_service.has_any_system_reward_available(
                standard_options
            ):
                return (
                    False,
                    "当前系统开关与奖池配置下没有任何可用奖励，无法开局。",
                    None,
                )

            webapp_ready = is_sudoku_webapp_configured()
            candidates: list[tuple[GameType, int]] = []
            if requested_type is not None:
                if requested_type == GameType.SUDOKU and not webapp_ready:
                    return (
                        False,
                        "当前站点未配置 telegram_webapp_url，数独玩法已自动禁用。",
                        None,
                    )
                if not cfg.get(f"{requested_type.value}_enabled", False):
                    return (
                        False,
                        f"玩法「{GAME_TYPE_LABELS.get(requested_type, requested_type.value)}」未启用。",
                        None,
                    )
                candidates.append((requested_type, 1))
            else:
                candidates = self._list_eligible_game_candidates(
                    cfg, webapp_ready=webapp_ready
                )

            if not candidates:
                return False, "当前没有可用的已启用玩法。", None

            chosen_type: GameType | None = None
            prepared_state: dict[str, Any] | None = None
            initial_image_bytes: bytes | None = None
            duration_seconds = 60

            # 若某个玩法准备阶段失败（如猜片无可用片源），从候选中移除并回退尝试其他已启用玩法
            remaining = list(candidates)
            while remaining:
                picked_type, _ = self.choices_fn(
                    remaining, [item[1] for item in remaining]
                )[0]
                remaining = [item for item in remaining if item[0] != picked_type]
                prepared = await self._prepare_round_payload(picked_type, cfg)
                if prepared is not None:
                    chosen_type = picked_type
                    prepared_state, duration_seconds, initial_image_bytes = prepared
                    break

            if chosen_type is None or prepared_state is None:
                return False, "所有已启用玩法均暂不可用，本次开局已跳过。", None

            now = self.clock()
            expires_at = now + timedelta(seconds=duration_seconds)
            round_obj = await self.game_repo.create_round(
                game_type=chosen_type.value,
                trigger_source=trigger_source,
                chat_id=chat_id,
                topic_id=topic_id,
                state_json=json.dumps(prepared_state, ensure_ascii=False),
                config_snapshot_json=json.dumps(cfg, ensure_ascii=False),
                triggered_by_user_id=triggered_by_user_id,
                started_at=now,
                expires_at=expires_at,
            )
            self.drop_state.has_active_round = True
            if initial_image_bytes is not None and chosen_type == GameType.QUIZ:
                self.drop_state.quiz_images[round_obj.id] = initial_image_bytes
            # 先登记超时任务再发卡片，保证发送阶段出错时本局仍会按时收口
            self._schedule_timeout_job(round_obj)
            try:
                await self._send_initial_round_card(
                    round_obj, prepared_state, initial_image_bytes=initial_image_bytes
                )
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.exception("发送游戏局 {} 开局卡片失败，已取消本局", round_obj.id)
                await self._abort_unsent_round_locked(round_obj)
                return False, f"开局卡片发送失败，本局已取消：{exc}", None
            get_behavior_watch(self.app).mark_shown(f"game:{round_obj.id}")
            await self.game_repo.save_round(round_obj)
            if chosen_type == GameType.QUIZ:
                self._schedule_quiz_stage_jobs(round_obj, duration_seconds)
            bucket = self.drop_state.get_topic_bucket(topic_id)
            bucket.last_triggered_at = now
            # 仅重置当前开局所在话题（含 General 话题 None），绝不误清其他话题已累计进度
            bucket.reset_counter()
            title = GAME_TYPE_LABELS.get(chosen_type, chosen_type.value)
            return True, f"已开启限时小游戏：**{title}**！", round_obj

    async def handle_group_message(
        self,
        *,
        user_id: int,
        username: str,
        text: str,
        topic_id: int | None,
        is_unscored: bool,
        is_flood_spam: bool = False,
    ) -> str | None:
        """处理主群文本消息：有进行中局时路由同话题作答，无局时按话题隔离更新内存掉落计数。

        热路径优化：当内存标记无活跃局时直接从配置缓存读取开关与阈值，常规群消息零数据库查询。

        Args:
            user_id: 发言 Telegram 用户 ID。
            username: 发言者展示名称。
            text: 已去除首尾空白的消息正文。
            topic_id: Forum Topic ID（普通群为 ``None``）。
            is_unscored: 是否在“不计积分”名单中。
            is_flood_spam: 是否已被 ``ScoreService`` 防刷屏检测判定为连续刷屏消息。

        Returns:
            若需向发言者回复 10 秒自毁的短纠错提示，返回提示文本；否则返回 ``None``。
        """
        if self.drop_state.has_active_round:
            chat_id = int(get_settings().telegram_chat_id)
            active_round = await self.game_repo.get_active_round(chat_id)
            if active_round is not None:
                # 话题群严格按 topic_id 隔离，避免其他业务话题发言误触进行中游戏局
                if active_round.topic_id != topic_id:
                    return None
                return await self._handle_active_round_message(
                    active_round,
                    user_id=user_id,
                    username=username,
                    text=text,
                )
            self.drop_state.has_active_round = False

        # 热路径直接读取缓存配置，模块关闭或常规聊天累计阶段绝不查库
        cfg = ConfigRepository.get_chat_drop_games_config()
        if not cfg["enable_chat_drop_games"]:
            return None

        allowed_topics: list[int] = cfg["allowed_topic_ids"]
        if allowed_topics and (topic_id is None or topic_id not in allowed_topics):
            return None

        bucket = self.drop_state.get_topic_bucket(topic_id)
        # “不计积分”名单、防刷屏触发消息、长度 < 2 的单字水贴或同一人在当前话题连续有效发言不计入进度
        if (
            is_unscored
            or is_flood_spam
            or len(text.strip()) < 2
            or bucket.last_counted_user_id == user_id
        ):
            return None

        now = self.clock()
        cooldown_minutes = int(cfg["cooldown_minutes"])
        if (
            self.drop_state.last_round_ended_at is not None
            and cooldown_minutes > 0
            and (now - self.drop_state.last_round_ended_at)
            < timedelta(minutes=cooldown_minutes)
        ):
            return None

        bucket.valid_message_count += 1
        bucket.active_user_ids.add(user_id)
        bucket.last_counted_user_id = user_id

        if len(bucket.active_user_ids) < int(cfg["min_active_users"]):
            return None
        if bucket.valid_message_count < int(cfg["min_messages"]):
            return None

        hit_guarantee = bucket.valid_message_count >= int(cfg["max_messages"])
        hit_prob = self.random_fn() < float(cfg["trigger_probability"])
        if not (hit_guarantee or hit_prob):
            return None

        # 触发聊天掉落：若因暂无可用奖励或并发冲突未成功，清空本话题计数静默跳过
        ok, _, _ = await self.start_round(
            None,
            trigger_source="chat_drop",
            topic_id=topic_id,
            triggered_by_user_id=user_id,
        )
        if not ok:
            bucket.reset_counter()
        return None

    async def _handle_active_round_message(
        self,
        round_obj: GameRound,
        *,
        user_id: int,
        username: str,
        text: str,
    ) -> str | None:
        """将同话题群消息分发给当前进行中游戏局的玩法处理器。"""
        if round_obj.game_type == GameType.QUIZ:
            return await self._handle_quiz_guess(
                round_obj.id, user_id=user_id, username=username, text=text
            )
        if round_obj.game_type == GameType.BOMB:
            return await self._handle_bomb_guess(
                round_obj.id, user_id=user_id, username=username, text=text
            )
        return None

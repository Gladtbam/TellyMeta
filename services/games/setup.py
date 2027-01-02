"""各玩法开局时的题目与初始状态。"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, NamedTuple

from models.orm import GameType
from services.games.boss_rules import BOSSES, create_boss
from services.games.common import parse_json_dict
from services.games.library import Poster, list_pools, pick_posters
from services.games.order_rules import create_order
from services.games.posters import make_tiles, shrink_posters
from services.games.quiz_media import (
    RECENT_QUIZ_LIMIT,
    build_title_mask_hint,
    mask_overview,
    pick_quiz_media_candidate,
)
from services.games.riddle_rules import create_riddle, list_riddles, pick_riddle
from services.games.rounds import GameRounds
from services.games.sudoku_puzzle import generate_unique_sudoku

# 影视排序避开最近多少局出过的影片
_RECENT_ORDER_LIMIT = 50


class PreparedRound(NamedTuple):
    """准备好的一局。

    Attributes:
        state: 初始状态，随这一局保存到数据库。
        quiz_image: 竞猜的原图。
        posters: 排序与翻牌用到的海报；图片都只保存在内存中。
    """

    state: dict[str, Any]
    quiz_image: bytes | None = None
    posters: Sequence[bytes] = ()


class RoundSetup(GameRounds):
    """为每种玩法准备开局所需的内容。"""

    async def _prepare_round(
        self, game_type: GameType, cfg: dict[str, Any]
    ) -> PreparedRound | None:
        """准备一局；暂时不能玩（例如片库中没有合适的影片）时返回 ``None``，由其他玩法代替。"""
        match game_type:
            case GameType.CHEST:
                return PreparedRound(
                    {"total_slots": cfg["chest_slots"], "winner_names": {}}
                )
            case GameType.QUIZ:
                return await self._prepare_quiz(cfg)
            case GameType.BOMB:
                return self._prepare_bomb(cfg)
            case GameType.SUDOKU:
                return self._prepare_sudoku(cfg)
            case GameType.BOSS:
                return PreparedRound(
                    create_boss(
                        self.choice_fn(BOSSES),
                        players=cfg["boss_players"],
                        max_attacks=cfg["boss_max_attacks"],
                        interval_seconds=cfg["boss_attack_interval_seconds"],
                    )
                )
            case GameType.RIDDLE:
                return await self._prepare_riddle(cfg)
            case GameType.ORDER:
                return await self._prepare_order(cfg)
            case GameType.MEMORY:
                return await self._prepare_memory(cfg)

    async def _prepare_quiz(self, cfg: dict[str, Any]) -> PreparedRound | None:
        recent = await self.game_repo.list_recent_states(
            GameType.QUIZ, RECENT_QUIZ_LIMIT
        )
        candidate = await pick_quiz_media_candidate(
            servers=await self.server_repo.get_all_enabled(),
            media_clients=self._media_clients,
            allowed_server_ids=cfg["quiz_server_ids"],
            tmdb_client=getattr(self.app.state, "tmdb_client", None),
            recent_titles=[
                parse_json_dict(state).get("accepted_titles") or [] for state in recent
            ],
        )
        if candidate is None:
            return None
        return PreparedRound(
            {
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
                "max_attempts": cfg["quiz_max_attempts"],
                "attempts": {},
            },
            quiz_image=candidate.image_bytes,
        )

    def _prepare_bomb(self, cfg: dict[str, Any]) -> PreparedRound:
        max_number = cfg["bomb_max_number"]
        return PreparedRound(
            {
                "low": 1,
                "high": max_number,
                "bomb": self.randint_fn(1, max_number),
                "safe_count": 0,
                "last_guesser_id": None,
                "safe_participant_ids": [],
                "participant_names": {},
                "recent_logs": [],
                "participation_reward": cfg["bomb_participation_reward"],
            }
        )

    def _prepare_sudoku(self, cfg: dict[str, Any]) -> PreparedRound:
        generated = generate_unique_sudoku(difficulty=cfg["sudoku_difficulty"])
        return PreparedRound(
            {
                "puzzle": generated.puzzle,
                "solution": generated.solution,
                "difficulty": generated.difficulty,
                "max_winners": cfg["sudoku_max_winners"],
                "min_solve_seconds": cfg["sudoku_min_solve_seconds"],
                "winner_names": {},
                "first_viewed_at": {},
            }
        )

    async def _prepare_riddle(self, cfg: dict[str, Any]) -> PreparedRound | None:
        riddles = list_riddles(self.config_repo.get_riddles_config())
        recent = await self.game_repo.list_recent_states(GameType.RIDDLE, len(riddles))
        riddle = pick_riddle(
            riddles, [parse_json_dict(state).get("question") or "" for state in recent]
        )
        if riddle is None:
            return None
        return PreparedRound(
            create_riddle(riddle, max_attempts=cfg["riddle_max_attempts"])
        )

    async def _prepare_order(self, cfg: dict[str, Any]) -> PreparedRound | None:
        recent = await self.game_repo.list_recent_states(
            GameType.ORDER, _RECENT_ORDER_LIMIT
        )
        posters = await self._pick_posters(
            cfg,
            cfg["order_count"],
            recent_titles=[
                film["title"]
                for state in recent
                for film in parse_json_dict(state).get("films") or []
            ],
            is_year_distinct=True,
        )
        if posters is None:
            return None
        return PreparedRound(
            create_order(posters)
            | {
                "max_winners": cfg["order_max_winners"],
                "max_attempts": cfg["order_max_attempts"],
                "min_solve_seconds": cfg["order_min_solve_seconds"],
                "attempts": {},
                "winner_names": {},
                "first_viewed_at": {},
            },
            posters=await asyncio.to_thread(
                shrink_posters, [poster.image for poster in posters]
            ),
        )

    async def _prepare_memory(self, cfg: dict[str, Any]) -> PreparedRound | None:
        pairs = cfg["memory_pairs"]
        posters = await self._pick_posters(cfg, pairs)
        if posters is None:
            return None
        return PreparedRound(
            {"pairs": pairs, "max_winners": cfg["memory_max_winners"], "results": {}},
            posters=await asyncio.to_thread(
                make_tiles, [poster.image for poster in posters]
            ),
        )

    async def _pick_posters(
        self,
        cfg: dict[str, Any],
        count: int,
        *,
        recent_titles: Sequence[str] = (),
        is_year_distinct: bool = False,
    ) -> list[Poster] | None:
        pools = await list_pools(
            await self.server_repo.get_all_enabled(),
            self._media_clients,
            cfg["quiz_server_ids"],
        )
        return await pick_posters(
            pools,
            count,
            recent_titles=recent_titles,
            is_year_distinct=is_year_distinct,
        )

    @property
    def _media_clients(self) -> dict[int, Any]:
        return getattr(self.app.state, "media_clients", None) or {}

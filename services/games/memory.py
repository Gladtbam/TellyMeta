"""海报翻牌：用最少的步数翻完。"""

from __future__ import annotations

import json
from typing import Any

from models.orm import GameRound, GameRoundStatus, GameType
from services.games.common import parse_json_dict
from services.games.follow import refresh_card_soon
from services.games.memory_board import MemoryBoard
from services.games.memory_rules import rank_results
from services.games.posters import to_data_url
from services.games.puzzle import PuzzleGames

_ENDED = "本局已经结束，下次要快一点哦！"


class MemoryGame(PuzzleGames):
    """每个人在自己的牌面上翻牌，截止后按步数排名发奖。"""

    async def get_memory_view(
        self, round_id: int, user_id: int
    ) -> dict[str, Any] | None:
        """页面上显示的牌面、进度与排名；只包含本人已经翻开的牌。

        Returns:
            找不到这一局时为 ``None``。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.game_type != GameType.MEMORY:
                return None
            now = self.clock()
            await self._expire_if_past_deadline_locked(round_obj, now)
            state = parse_json_dict(round_obj.state_json)
            names = {uid: result["name"] for uid, result in state["results"].items()}
            view = await self._build_round_view(round_obj, user_id, now, names)
        # 开始新的一局后，上一局的海报与牌面都不再保留
        tiles = self.drop_state.posters.get(round_id, [])
        board = self.drop_state.memory_boards.get(user_id) if tiles else None
        ranking = rank_results(state)
        elapsed = (board.finished_at or now) - board.started_at if board else None
        return {
            **view,
            "max_winners": state["max_winners"],
            "cards": state["pairs"] * 2,
            "is_started": board is not None,
            "is_finished": user_id in ranking,
            "faces": {
                index: to_data_url(tiles[board.faces[index]])
                for index in (board.list_shown() if board else ())
                if board is not None
            },
            "opened": board.opened if board else None,
            "steps": board.steps if board else 0,
            "elapsed_seconds": int(elapsed.total_seconds()) if elapsed else 0,
            "my_place": ranking.index(user_id) + 1 if user_id in ranking else None,
            "results": [
                {"user_id": uid, **state["results"][str(uid)]} for uid in ranking
            ],
        }

    async def _find_open_round(self, round_id: int) -> GameRound | None:
        """可以翻牌的一局；已经结束或不存在时返回 ``None``。"""
        round_obj = await self.game_repo.get_round_by_id(round_id)
        if (
            round_obj is None
            or round_obj.game_type != GameType.MEMORY
            or round_obj.status != GameRoundStatus.ACTIVE
            or self.clock() >= round_obj.expires_at
            or round_id not in self.drop_state.posters
        ):
            return None
        return round_obj

    async def start_memory(self, round_id: int, user_id: int, username: str) -> str:
        """给本人发一副牌并开始计时，返回不能开始的原因；已经开始过时不重新发牌。"""
        round_obj = await self._find_open_round(round_id)
        if round_obj is None:
            return _ENDED
        if self._is_admin_blocked(user_id, await self._resolve_round_config(round_obj)):
            return "管理员当前已设为不参与小游戏。"
        cards = len(self.drop_state.posters[round_id])
        self.drop_state.memory_boards.setdefault(
            user_id, MemoryBoard.deal(username or str(user_id), cards, self.clock())
        )
        return ""

    async def flip_card(
        self, round_id: int, user_id: int, index: int
    ) -> tuple[str, dict[str, Any] | None]:
        """翻开自己牌面上的一张牌；全部翻完时记下成绩。

        Args:
            round_id: 哪一局。
            user_id: 翻牌的人。
            index: 牌的位置，从 0 开始。

        Returns:
            不能翻开的原因，以及翻开后的图片与进度；两者必有一个为空。
        """
        if await self._find_open_round(round_id) is None:
            return _ENDED, None
        # 从这里到翻牌之间不能有等待，否则同时到达的两次请求会互相覆盖
        board = self.drop_state.memory_boards.get(user_id)
        if board is None:
            return "请先点「开始翻牌」。", None
        if not board.can_flip(index):
            return "这张牌已经翻开了。", None
        is_match = board.flip(index, self.clock())
        image = self.drop_state.posters[round_id][board.faces[index]]
        if board.finished_at is not None:
            await self._save_result(round_id, user_id, board)
        return "", {
            "image": to_data_url(image),
            "is_match": is_match,
            "steps": board.steps,
            "is_finished": board.finished_at is not None,
        }

    async def _save_result(
        self, round_id: int, user_id: int, board: MemoryBoard
    ) -> None:
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.status != GameRoundStatus.ACTIVE:
                return
            state = parse_json_dict(round_obj.state_json)
            state["results"][str(user_id)] = {
                "name": board.name,
                "steps": board.steps,
                "seconds": board.seconds,
            }
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)
        refresh_card_soon(self.app, round_id)

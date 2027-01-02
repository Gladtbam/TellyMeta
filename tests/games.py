"""小游戏测试共用的工具。"""

import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from core.database import async_session
from core.randomness import random
from core.time_utils import utc_now
from models.orm import GameType
from repositories.game_repo import GameRepository
from services.game_service import GameService
from tests.support import AppEnv, login
from tests.test_quiz import Shelf

ADMIN, FIRST, SECOND, THIRD, FOURTH = 1, 11, 12, 13, 14


class Player:
    """操作一局小游戏；随机积分固定取上限或下限。"""

    def __init__(
        self,
        env: AppEnv,
        *,
        highest: bool,
        random_fn: Callable[[], float] = random,
    ) -> None:
        self.env = env
        self.highest = highest
        self.random_fn = random_fn
        self.now = utc_now()
        self.round_id = 0

    async def run(self, method: str, *args: Any, **kwargs: Any) -> Any:
        async with async_session() as session:
            service = GameService(
                self.env.app,
                session,
                clock=lambda: self.now,
                random_fn=self.random_fn,
                randint_fn=lambda low, high: high if self.highest else low,
            )
            return await getattr(service, method)(*args, **kwargs)

    async def start(self, game: GameType) -> dict[str, Any]:
        """开始一局并返回其内部状态，例如数独的答案。"""
        started, message, round_obj = await self.run(
            "start_round",
            game,
            trigger_source="manual",
            topic_id=None,
            triggered_by_user_id=ADMIN,
        )
        assert started, message
        self.round_id = round_obj.id
        return json.loads(round_obj.state_json)

    async def say(self, user_id: int, text: str) -> str | None:
        return await self.run(
            "handle_group_message",
            user_id=user_id,
            username=str(user_id),
            text=text,
            topic_id=None,
            is_unscored=False,
        )

    async def state(self) -> dict[str, Any]:
        async with async_session() as session:
            round_obj = await GameRepository(session).get_round_by_id(self.round_id)
            assert round_obj is not None
            return json.loads(round_obj.state_json) | {"status": round_obj.status}

    async def time_out(self) -> None:
        """时间到，结束这一局。"""
        self.now += timedelta(hours=1)
        await self.run("settle_or_expire_round", self.round_id)

    @property
    def card(self) -> str:
        """群里这张卡片现在的文字。"""
        texts = [
            args[1 if name == "send_message" else 2]
            for name, args, _ in self.env.telegram.calls
            if name in ("send_message", "edit_message")
        ]
        return texts[-1]

    async def awards(self) -> dict[int, int]:
        async with async_session() as session:
            records = await GameRepository(session).list_awards_for_round(self.round_id)
            return {record.user_id: record.points_delta for record in records}


async def save_points_only(api: Any, low: int, high: int) -> None:
    """通过设置接口保存奖励范围，只发积分。"""
    url, headers = "/api/settings/system/games", login(ADMIN)
    body = (await api.get(url, headers=headers)).json()
    body |= {"reward_points_min": low, "reward_points_max": high}
    for kind in ("traffic", "extend", "code_signup", "code_renew"):
        body[f"reward_{kind}_enabled"] = False
    response = await api.post(url, json=body, headers=headers)
    assert response.status_code == 200, response.text


async def add_library(env: AppEnv, **libraries: int | list[str]) -> Shelf:
    """添加一台有影片的媒体服务器。"""
    server_id = await env.add_server(name="Emby")
    shelf = Shelf(server_id, "emby", **libraries)
    env.app.state.media_clients[server_id] = shelf.client
    return shelf

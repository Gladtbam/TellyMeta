"""小程序接口：没收到响应而重试时不重复扣分，激活码与服务地址不外泄。"""

import gc
from datetime import timedelta
from typing import Any

import httpx2
import pytest
from loguru import logger
from sqlalchemy import func, select

from core.database import async_session
from core.time_utils import utc_now
from models.orm import ActiveCode, Lottery, RedPacket, TelegramUser
from tests.support import AppEnv, login

ADMIN, ME = 1, 9
RENEW = "/accounts/{server_id}/renew"
RED_PACKET = {"total_points": 30, "shares": 3, "source": "own"}
LOTTERY = {
    "title": "抽奖",
    "prizes": [{"kind": "points", "amount": 5, "quantity": 1}],
    "draw_at": (utc_now() + timedelta(hours=1)).isoformat(),
}


class Client:
    """以同一成员的身份调用小程序接口。"""

    def __init__(self, env: AppEnv, api: httpx2.AsyncClient) -> None:
        self.env, self.api, self.server_id = env, api, 0

    async def post(
        self, path: str, body: Any = None, *, key: str = "", user_id: int = ME
    ) -> httpx2.Response:
        response = await self.api.post(
            f"/api/miniapp{path.format(server_id=self.server_id)}",
            json=body,
            headers=login(user_id) | ({"X-Idempotency-Key": key} if key else {}),
        )
        await self.env.settle()
        return response

    async def score(self) -> int:
        async with async_session() as session:
            user = await session.get(TelegramUser, ME)
            assert user is not None
            return user.score


@pytest.fixture
async def client(env: AppEnv, api: httpx2.AsyncClient) -> Client:
    client = Client(env, api)
    client.server_id, media = await env.add_media_server(
        "emby", rename_points_mode="fixed", rename_points_fixed=30
    )
    await env.add_user(ADMIN, score=500)
    await env.add_user(ME, score=500)
    await env.add_account(ME, client.server_id, media.add_user("u9"))
    return client


@pytest.mark.parametrize(
    ("path", "body"), [(RENEW, None), ("/accounts/{server_id}/rename", "name")]
)
async def test_retry_is_charged_once(client: Client, path: str, body: str | None):
    async def send(key: str, name: str) -> dict[str, Any]:
        response = await client.post(path, {body: name} if body else None, key=key)
        return response.json()

    body = body and "media_name"
    first = await send("a", "newname")
    assert first["success"], first
    charged = await client.score()
    assert charged < 500
    assert await send("a", "newname") == first
    assert await client.score() == charged
    # 换了标识就是新的操作：改名再次扣分，续期则因有效期充足被拒绝
    assert (await send("b", "another"))["success"] is (body is not None)
    assert (await client.score() < charged) is (body is not None)


@pytest.mark.parametrize(
    ("path", "body", "model"),
    [("/red_packets", RED_PACKET, RedPacket), ("/lotteries", LOTTERY, Lottery)],
)
async def test_retry_sends_one_card(client: Client, path: str, body: Any, model: Any):
    first = await client.post(path, body, key="a", user_id=ADMIN)
    assert first.status_code == 200, first.text
    again = await client.post(path, body, key="a", user_id=ADMIN)
    assert again.json() == first.json()
    async with async_session() as session:
        assert await session.scalar(select(func.count()).select_from(model)) == 1


async def test_failures_are_not_remembered(client: Client):
    """失败后修正了原因，用同一标识重试应当重新执行。"""
    async with async_session() as session:
        user = await session.get(TelegramUser, ME)
        assert user is not None
        user.score = 0
        await session.commit()
    assert not (await client.post(RENEW, key="a")).json()["success"]
    async with async_session() as session:
        user = await session.get(TelegramUser, ME)
        assert user is not None
        user.score = 500
        await session.commit()
    assert (await client.post(RENEW, key="a")).json()["success"]


async def test_codes_stay_out_of_logs_and_memory(client: Client):
    """激活码由请求体传递、不写日志；随意尝试的激活码不会一直占用内存。"""
    async with async_session() as session:
        session.add(
            ActiveCode(
                code="SECRETCODE",
                type="renew",
                server_id=client.server_id,
                expires_at=utc_now() + timedelta(days=1),
            )
        )
        await session.commit()
    lines: list[str] = []
    sink = logger.add(lines.append, level="INFO")
    try:
        for code in ("WRONGCODE1", "WRONGCODE2", "SECRETCODE"):
            done = await client.post("/redeem_code", {"code": code}, key=code)
    finally:
        logger.remove(sink)
    assert done.json()["success"], done.text
    assert "激活码兑换成功" in "".join(lines)
    assert "CODE" not in "".join(lines)
    gc.collect()
    assert not client.env.app.state._miniapp_idempotency.locks

    assert (await client.post("/redeem_code", {"code": "x" * 65})).status_code == 422
    assert (await client.post("/redeem_code?code=SECRETCODE")).status_code == 422


async def test_server_address_is_for_members_only(
    client: Client, monkeypatch: pytest.MonkeyPatch
):
    """任何人都能打开小程序，不能借此看到服务器的地址，尤其是内网地址。"""
    await client.env.add_media_server(
        "jellyfin", url="http://10.0.0.8:8096", registration_mode="open", tos="协议"
    )

    async def servers() -> list[dict[str, Any]]:
        response = await client.api.get("/api/miniapp/me", headers=login(ME))
        return response.json()["available_servers"]

    [offered] = await servers()
    assert (offered["server_url"], offered["tos"]) == ("http://10.0.0.8:8096", "协议")

    async def absent(*_: Any) -> None:
        return None

    monkeypatch.setattr(client.env.telegram, "get_participant", absent)
    [hidden] = await servers()
    assert (hidden["server_url"], hidden["tos"]) == ("", None)
    assert hidden["server_name"] == offered["server_name"]

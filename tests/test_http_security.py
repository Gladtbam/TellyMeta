"""对外接口：登录凭据、权限、Webhook、请求大小与静态文件。"""

import json
import re
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, Request
from fastapi.routing import APIRoute
from sqlalchemy import select

import main
from core.database import async_session
from core.static_files import mount_miniapp
from models.orm import ServerInstance
from routes.giveaways_api import router as giveaways_router
from routes.member_services_api import router as member_services_router
from routes.miniapp_api import router as miniapp_router
from routes.request_guard import MAX_API_BODY_BYTES
from routes.settings_api import router as settings_router
from tests.support import AppEnv, login, sign_init_data

ADMIN_URL = "/api/settings/system"


def endpoints(router: Any) -> Iterator[tuple[str, str]]:
    """列出路由器内的全部接口，路径参数统一替换为 1。"""
    for route in router.routes:
        if isinstance(route, APIRoute):
            path = re.sub(r"\{[^}]+\}", "1", route.path)
            for method in sorted(route.methods or ()):
                yield method, path


SETTINGS_ENDPOINTS = list(endpoints(settings_router))
MINIAPP_ENDPOINTS = [
    *endpoints(miniapp_router),
    *endpoints(member_services_router),
    *endpoints(giveaways_router),
]


@pytest.fixture
async def users(live_env: AppEnv) -> None:
    await live_env.add_user(1, is_admin=True)
    await live_env.add_user(2, 4)


def forged_credentials() -> dict[str, str]:
    valid = sign_init_data(1)
    as_admin = json.dumps({"id": 1})
    return {
        "空": "",
        "乱码": "a=b",
        "其他 Bot 的 Token": sign_init_data(1, bot_token="123:other"),
        "签名后改成管理员": sign_init_data(2, tamper={"user": as_admin}),
        "已过期": sign_init_data(1, age=7200),
        "未来时间": sign_init_data(1, age=-3600),
        "没有签名": re.sub("&hash=[^&]*", "", valid),
        "空签名": re.sub("hash=[^&]*", "hash=", valid),
        "非 ASCII 签名": re.sub("hash=[^&]*", "hash=%E4%BD%A0", valid),
    }


@pytest.mark.usefixtures("users")
async def test_forged_credentials_are_rejected(api: httpx2.AsyncClient):
    assert (await api.get(ADMIN_URL, headers=login(1))).status_code == 200
    for name, credential in forged_credentials().items():
        headers = {"X-Telegram-Init-Data": credential}
        response = await api.get(ADMIN_URL, headers=headers)
        assert response.status_code in (400, 401, 403, 422), name


@pytest.mark.usefixtures("users")
async def test_every_endpoint_requires_login(api: httpx2.AsyncClient):
    assert len(SETTINGS_ENDPOINTS) > 30
    assert len(MINIAPP_ENDPOINTS) > 15
    for method, path in SETTINGS_ENDPOINTS + MINIAPP_ENDPOINTS:
        headers = {"X-Telegram-Init-Data": "user=1&hash=0"}
        response = await api.request(method, path, headers=headers, json={})
        assert response.status_code == 401, (method, path)


@pytest.mark.usefixtures("users")
async def test_admin_endpoints_reject_normal_users(api: httpx2.AsyncClient):
    admin_only = SETTINGS_ENDPOINTS + [
        endpoint for endpoint in MINIAPP_ENDPOINTS if "/admin/" in endpoint[1]
    ]
    for method, path in admin_only:
        response = await api.request(method, path, headers=login(2), json={})
        assert response.status_code == 403, (method, path)


@pytest.mark.usefixtures("users")
async def test_users_cannot_touch_other_accounts(
    api: httpx2.AsyncClient, live_env: AppEnv
):
    server_id, media = await live_env.add_media_server("emby")
    media_id = media.add_user("victim")
    await live_env.add_account(4, server_id, media_id)
    account_calls = [
        (method, path.replace("/1", f"/{server_id}"))
        for method, path in MINIAPP_ENDPOINTS
        if "/accounts/" in path and method != "GET"
    ]
    assert account_calls
    for method, path in account_calls:
        response = await api.request(method, path, headers=login(2), json={})
        assert response.status_code >= 400 or not response.json().get("success"), path
    assert media.can_login(media_id)
    assert not media.writes


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/.env"])
async def test_internal_pages_are_hidden(api: httpx2.AsyncClient, path: str):
    assert (await api.get(path)).status_code == 404


class Upload:
    """记录请求体是否被读取的上传内容。"""

    def __init__(self) -> None:
        self.was_read = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.was_read = True
        yield b"[" + b"{}," * 1000 + b"{}]"


@pytest.mark.usefixtures("users")
async def test_anonymous_body_is_never_read(
    api: httpx2.AsyncClient, live_env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    """解析 JSON 会占用数十倍内存，因此必须先验证身份再读取请求体。"""
    await live_env.add_server(name="影院")
    parsed: list[bytes] = []
    original = Request.body

    async def body(self: Request) -> bytes:
        parsed.append(await original(self))
        return parsed[-1]

    monkeypatch.setattr(Request, "body", body)
    json_type = {"Content-Type": "application/json"}
    for url, headers in (
        ("/webhook/emby", {}),
        ("/webhook/sonarr?token=wrong", {}),
        ("/webhook/emby", {"Host": "a?"}),
        ("/%77ebhook/emby", {}),
        ("/api/miniapp/issues", {"Host": "a?"}),
        ("/api/miniapp/issues", {}),
        ("/api/miniapp/issues", {"X-Telegram-Init-Data": "user=1&hash=0"}),
    ):
        response = await api.post(url, content=b"[]", headers={**json_type, **headers})
        assert response.status_code in (401, 403), url
        assert set(response.json()) >= {"code", "message"}
    assert not parsed

    # 登录后仍限制大小：任何 Telegram 用户都能取得有效的登录凭据
    headers = {**json_type, **login(2)}
    url = "/api/miniapp/issues"
    large = b"[" + b"0," * MAX_API_BODY_BYTES + b"0]"
    assert (await api.post(url, content=large, headers=headers)).status_code == 413
    upload = Upload()
    assert (await api.post(url, content=upload, headers=headers)).status_code == 411
    assert not parsed
    assert (await api.post(url, content=b"{}", headers=headers)).status_code == 422
    assert parsed


async def test_oversized_body_is_rejected(api: httpx2.AsyncClient):
    body = b'{"code":"' + b"a" * main.MAX_REQUEST_BODY_BYTES + b'"}'
    response = await api.post(
        "/api/miniapp/issues",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413


async def test_webhook_token(api: httpx2.AsyncClient, live_env: AppEnv):
    server_id = await live_env.add_server(name="影院")
    async with async_session() as session:
        stored_hash = await session.scalar(
            select(ServerInstance.webhook_token_hash).where(
                ServerInstance.id == server_id
            )
        )
    assert stored_hash

    for token in ("", "wrong", stored_hash, "' OR 1=1 --"):
        response = await api.post("/webhook/emby", params={"token": token}, json={})
        assert response.status_code in (401, 403, 422), token
    response = await api.post("/webhook/emby", params={"token": "影院-token"}, json={})
    assert response.status_code not in (401, 403)


@pytest.fixture
async def miniapp(tmp_path: Path):
    dist = tmp_path / "web" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<title>TellyMeta</title>", encoding="utf-8")
    (dist / "assets" / "app-1a2b.js").write_text("app()", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("SECRET", encoding="utf-8")
    app = FastAPI()
    mount_miniapp(app, dist=dist)
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_miniapp_files_and_cache(miniapp: httpx2.AsyncClient):
    page = await miniapp.get("/webapp/settings/servers/1")
    assert "TellyMeta" in page.text, "前端路由应回退到入口页面"
    assert page.headers["cache-control"] == "no-cache"
    asset = await miniapp.get("/webapp/assets/app-1a2b.js")
    assert "immutable" in asset.headers["cache-control"]
    assert (await miniapp.get("/webapp/assets/missing.js")).status_code == 404


async def test_path_traversal_does_not_leak(miniapp: httpx2.AsyncClient):
    steps = ["../", "..%2f", "%2e%2e/", "%2e%2e%2f", "..%5c", "%252e%252e%252f"]
    for base in ("/webapp/", "/webapp/assets/", "/webapp//"):
        for step in steps:
            for depth in range(1, 6):
                response = await miniapp.get(f"{base}{step * depth}secret.txt")
                assert "SECRET" not in response.text


async def test_unbuilt_miniapp_explains_itself(tmp_path: Path):
    app = FastAPI()
    mount_miniapp(app, dist=tmp_path)
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as c:
        response = await c.get("/webapp/")
    assert response.status_code == 503
    assert "小程序尚未构建" in response.text

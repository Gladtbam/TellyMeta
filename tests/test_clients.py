"""外部服务客户端：代理、超时、重试与路径映射。"""

import contextlib
import json
from typing import Any

import httpx2
import pytest
from openai import OpenAIError

import clients.base_client as base_client
from clients.ai_client import AIClientWarper
from clients.base_client import BaseClient
from clients.sonarr_client import SonarrClient
from clients.tmdb_client import TmdbClient
from core.config import get_settings
from core.database import async_session
from models.schemas import ServerCreate, ServerUpdate
from services import server_clients
from services.server_service import ServerService
from services.user_service import Result
from tests.support import AppEnv

CLIENT_MAPS = {
    "emby": "media_clients",
    "jellyfin": "media_clients",
    "sonarr": "sonarr_clients",
    "radarr": "radarr_clients",
    "qbittorrent": "qb_clients",
}


@pytest.fixture
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    async def skip(_delay: float) -> None:
        return None

    monkeypatch.setattr(base_client.asyncio, "sleep", skip)


def uses_proxy(client: Any) -> bool:
    mounts = client._client._mounts.values()
    return any("Proxy" in type(getattr(t, "_pool", None)).__name__ for t in mounts)


@pytest.mark.parametrize("kind", CLIENT_MAPS)
async def test_reloaded_client_keeps_proxy_and_is_closed_on_delete(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch, kind: str
):
    monkeypatch.setattr(get_settings(), "proxy", "http://127.0.0.1:9")
    server_id = await env.add_server(name=kind, server_type=kind)
    async with async_session() as session:
        service = ServerService(env.app, session)
        await service.reload_client(await service.server_repo.get_by_id(server_id))  # type: ignore[arg-type]
        client = getattr(env.app.state, CLIENT_MAPS[kind])[server_id]
        assert uses_proxy(client)

        await service.delete_server(server_id)
    assert client._client.is_closed


class Site:
    """新增服务器时访问到的网站；``reply`` 决定它如何回应。"""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.reply = httpx2.Response(200, json={"version": "4"})
        self.error: Exception | None = None

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.error:
            raise self.error
        return self.reply


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Site:
    site = Site()
    original = server_clients.create_http_client

    def create(base_url: str) -> httpx2.AsyncClient:
        client = original(base_url)
        client._transport = httpx2.MockTransport(site.handle)
        client._mounts = {}
        return client

    monkeypatch.setattr(server_clients, "create_http_client", create)
    return site


NOT_A_SERVER = "不是所选类型的服务器"


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (httpx2.Response(401), "API Key 无效"),
        (httpx2.Response(404), NOT_A_SERVER),
        (httpx2.Response(302, headers={"Location": "/login"}), NOT_A_SERVER),
        (httpx2.Response(200, html="<title>路由器</title>"), NOT_A_SERVER),
        (httpx2.Response(502), "502"),
        (None, "refused"),
    ],
)
@pytest.mark.parametrize("kind", ["emby", "jellyfin", "sonarr", "radarr"])
async def test_wrong_address_or_key_is_reported(
    env: AppEnv, site: Site, kind: str, reply: httpx2.Response | None, reason: str
):
    """以前不会真正访问服务器，地址或密钥填错也提示“添加成功并已上线”。"""
    if reply is None:
        site.error = httpx2.ConnectError("refused")
    else:
        site.reply = reply
    async with async_session() as session:
        service = ServerService(env.app, session)
        result = await service.add_server(
            ServerCreate(name="s", server_type=kind, url="http://s.test", api_key="k")
        )
        assert not result.success and reason in result.message
        assert not await service.server_repo.get_all()
    assert not getattr(env.app.state, CLIENT_MAPS[kind])
    assert len(site.requests) == 1


async def test_connection_check_looks_like_other_requests(env: AppEnv, site: Site):
    """部分防火墙按 User-Agent 放行，校验请求必须与正常请求一致。"""
    server = ServerCreate(
        name="s", server_type="sonarr", url="http://s.test", api_key="k"
    )
    async with async_session() as session:
        assert (await ServerService(env.app, session).add_server(server)).success
    (client,) = env.app.state.sonarr_clients.values()
    await client.get("/any", raw=True)
    first, second = site.requests
    assert first.headers["user-agent"] == second.headers["user-agent"]


async def test_hidden_key_is_not_sent_to_another_host(env: AppEnv, site: Site):
    server_id = await env.add_server(server_type="sonarr", url="http://sonarr.test")

    async def update(**fields: Any) -> Result:
        async with async_session() as session:
            service = ServerService(env.app, session)
            server = await service.server_repo.get_by_id(server_id)
            assert server is not None
            return await service.update_server(server, ServerUpdate(**fields))

    for api_key in (None, "******"):
        result = await update(url="http://attacker.test", api_key=api_key)
        assert not result.success and "重新填写" in result.message
    assert not site.requests
    assert (await update(url="http://sonarr.test:8989")).success
    assert (await update(url="http://new.test", api_key="new")).success
    assert site.requests[-1].headers["x-api-key"] == "new"


async def test_added_server_is_ready_without_restart(env: AppEnv, site: Site):
    async with async_session() as session:
        result = await ServerService(env.app, session).add_server(
            ServerCreate(
                name="剧集", server_type="sonarr", url="http://s.test", api_key="k"
            )
        )
    assert result.success, result.message
    (client,) = env.app.state.sonarr_clients.values()
    assert client._client.timeout.read == 30.0
    assert client.server_name == "剧集"


def test_path_mapping_prefers_longest_whole_directory():
    def local_path(mappings: dict[str, str], path: str | None) -> str | None:
        http = httpx2.AsyncClient(base_url="http://a.test")
        return SonarrClient(http, "k", path_mappings=mappings).to_local_path(path)

    mappings = {"/tv": "/mnt/tv", "/tv/anime": "/mnt/anime"}
    assert local_path(mappings, "/tv/A/1.mkv") == "/mnt/tv/A/1.mkv"
    assert local_path(mappings, "/tv/anime/B") == "/mnt/anime/B"
    assert local_path(mappings, "/tv-uhd/C") == "/tv-uhd/C"
    assert local_path(mappings, "/tv") == "/mnt/tv"
    assert local_path(mappings, None) is None
    assert local_path({"/tv/": "/mnt/tv/"}, "/tv/A") == "/mnt/tv/A"
    assert local_path({"D:\\media": "/mnt/m"}, "D:\\media\\x") == "/mnt/m\\x"


@pytest.mark.usefixtures("no_retry_delay")
async def test_rate_limit_gives_up():
    requests = 0

    def handle(_request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        assert requests <= 10, "限流时不能无限重试"
        return httpx2.Response(429, headers={"Retry-After": "0"})

    transport = httpx2.MockTransport(handle)
    client = TmdbClient(
        httpx2.AsyncClient(base_url="http://t.test", transport=transport), "k"
    )
    with pytest.raises(httpx2.HTTPStatusError):
        await client.get_movie_details(1)


@pytest.mark.usefixtures("no_retry_delay")
@pytest.mark.parametrize(("method", "retried"), [("GET", True), ("POST", False)])
async def test_only_reads_are_retried_after_timeout(method: str, retried: bool):
    """写操作可能已经生效，超时后重试会重复添加。"""
    requests = 0

    def handle(_request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        raise httpx2.ReadTimeout("slow")

    transport = httpx2.MockTransport(handle)
    client = BaseClient(
        httpx2.AsyncClient(base_url="http://x.test", transport=transport)
    )
    with pytest.raises(httpx2.TimeoutException):
        await client._request(method, "/a", raw=True)
    assert (requests > 1) == retried


@pytest.mark.usefixtures("no_retry_delay")
async def test_outage_alerts_do_not_flap():
    """单个接口报错不算服务器异常；真正断线时只报一次异常和一次恢复。"""
    events: list[str] = []
    down = False

    def handle(request: httpx2.Request) -> httpx2.Response:
        if down:
            raise httpx2.ConnectError("refused")
        return httpx2.Response(500 if request.url.path == "/bad" else 200, json={})

    async def on_error(*_: Any) -> None:
        events.append("error")

    async def on_recovered(*_: Any) -> None:
        events.append("recovered")

    transport = httpx2.MockTransport(handle)
    client = BaseClient(
        httpx2.AsyncClient(base_url="http://x.test", transport=transport)
    )
    client.set_request_hooks(
        on_request_error=on_error, on_request_recovered=on_recovered
    )

    async def call(path: str) -> None:
        with contextlib.suppress(httpx2.HTTPError):
            await client._request("GET", path, raw=True)

    for _ in range(3):
        await call("/bad")
        await call("/ok")
    assert events.count("recovered") == 0

    events.clear()
    down = True
    await call("/ok")
    down = False
    await call("/ok")
    assert events == ["error", "recovered"]


async def test_ai_translation():
    replies = [
        (429, {"error": {"message": "slow down"}}),
        (200, "你好"),
        (200, "hello"),
        (401, {"error": {"message": "bad key"}}),
    ]
    bodies: list[Any] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        status, content = replies.pop(0)
        if status != 200:
            return httpx2.Response(status, headers={"retry-after": "0"}, json=content)
        message = {"role": "assistant", "content": content}
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        completion = {"id": "1", "object": "chat.completion", "created": 1}
        return httpx2.Response(
            200, json=completion | {"model": "m", "choices": [choice]}
        )

    client = AIClientWarper("http://ai.test/v1", "key", "model-x", temperature=0.3)
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
    client.client = client.client.with_options(http_client=http)

    assert await client.translate("Title", "hi") == "你好"
    assert len(bodies) == 2, "限流后应重试"
    assert bodies[0]["model"] == "model-x"
    assert bodies[0]["temperature"] == 0.3
    assert await client.translate("Title", "hi") is None, "没有译成中文时不采用"
    with pytest.raises(OpenAIError):
        await client.translate("Title", "hi")
    await client.close()

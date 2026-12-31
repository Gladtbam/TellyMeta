"""小程序里的媒体库设置：NSFW 标记、求片绑定，以及服务器连不上时的提示。"""

from typing import Any

import httpx2
import pytest

from core.database import async_session
from models.orm import ServerInstance
from tests.support import MEDIA_KINDS, NORMAL_LIBRARY, NSFW_LIBRARY, AppEnv, login

ADMIN = 1
KINDS = pytest.mark.parametrize("kind", MEDIA_KINDS)


async def call(
    api: httpx2.AsyncClient, method: str, path: str, json: Any = None
) -> httpx2.Response:
    url = f"/api/settings/{path}"
    return await api.request(method, url, headers=login(ADMIN), json=json)


async def nsfw_libraries(api: httpx2.AsyncClient, server_id: int) -> set[str]:
    response = await call(api, "GET", f"servers/{server_id}/nsfw_libraries")
    assert response.status_code == 200, response.text
    return {each["id"] for each in response.json() if each["is_nsfw"]}


@KINDS
async def test_marking_a_library_twice_keeps_it_marked(
    env: AppEnv, api: httpx2.AsyncClient, kind: str
):
    server_id, _ = await env.add_media_server(kind)
    path = f"servers/{server_id}/nsfw_libraries/{NSFW_LIBRARY}"
    for is_nsfw in (True, True, False, False, True):
        response = await call(api, "POST", path, json={"is_nsfw": is_nsfw})
        assert response.json()["success"], response.text
        expected = {NSFW_LIBRARY} if is_nsfw else set()
        assert await nsfw_libraries(api, server_id) == expected


async def test_subfolders_follow_their_library(
    env: AppEnv, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    server_id, _ = await env.add_media_server(
        "emby", nsfw_sub_library_ids=f"{NORMAL_LIBRARY}_7"
    )
    client = env.app.state.media_clients[server_id]
    folders = await client.get_selectable_media_folders()
    for folder in folders:
        folder.SubFolders = [folder.model_copy(update={"Id": "5"})]

    async def selectable() -> list[object]:
        return folders

    monkeypatch.setattr(client, "get_selectable_media_folders", selectable)
    path = f"servers/{server_id}/nsfw_libraries/{NSFW_LIBRARY}"

    async def saved() -> str | None:
        async with async_session() as session:
            server = await session.get_one(ServerInstance, server_id)
            return server.nsfw_sub_library_ids

    await call(api, "POST", path, json={"is_nsfw": True})
    assert await saved() == "|".join(
        sorted([f"{NORMAL_LIBRARY}_7", f"{NSFW_LIBRARY}_5"])
    )
    await call(api, "POST", path, json={"is_nsfw": False})
    assert await saved() == f"{NORMAL_LIBRARY}_7"


@KINDS
async def test_libraries_show_their_binding(
    env: AppEnv, api: httpx2.AsyncClient, kind: str
):
    server_id, _ = await env.add_media_server(kind)
    arr_id = await env.add_server(name="Movies", server_type="radarr")
    libraries = (await call(api, "GET", f"servers/{server_id}/libraries")).json()
    name = libraries[0]["name"]
    assert {each["binding"] for each in libraries} == {None}

    path = f"servers/{server_id}/bindings/{name}"
    body = {"arr_id": arr_id, "quality_profile_id": 4, "root_folder": "/movies"}
    assert (await call(api, "POST", path, json=body)).json()["success"]
    libraries = (await call(api, "GET", f"servers/{server_id}/libraries")).json()
    assert libraries[0]["binding"] == {
        **body,
        "arr_name": "Movies",
        "arr_type": "radarr",
    }

    assert (await call(api, "DELETE", path)).json()["success"]
    libraries = (await call(api, "GET", f"servers/{server_id}/libraries")).json()
    assert libraries[0]["binding"] is None


async def test_binding_needs_a_sonarr_or_radarr(env: AppEnv, api: httpx2.AsyncClient):
    server_id, _ = await env.add_media_server("emby")
    body = {"arr_id": server_id, "quality_profile_id": 4, "root_folder": "/movies"}
    path = f"servers/{server_id}/bindings/Movies"
    response = await call(api, "POST", path, json=body)
    assert response.status_code == 404
    assert "Sonarr/Radarr" in response.json()["message"]


@pytest.mark.parametrize("path", ["libraries", "nsfw_libraries"])
async def test_unreachable_server_is_named_as_the_cause(
    env: AppEnv, api: httpx2.AsyncClient, path: str, monkeypatch: pytest.MonkeyPatch
):
    server_id, _ = await env.add_media_server("jellyfin")

    async def refuse() -> None:
        raise httpx2.ConnectError("All connection attempts failed")

    client = env.app.state.media_clients[server_id]
    monkeypatch.setattr(client, "get_libraries", refuse)
    response = await call(api, "GET", f"servers/{server_id}/{path}")
    assert response.status_code == 502
    assert response.json()["code"] == "SERVER_UNREACHABLE"
    assert "attempts" not in response.text

    env.app.state.media_clients.clear()
    response = await call(api, "GET", f"servers/{server_id}/{path}")
    assert (response.status_code, response.json()["code"]) == (404, "SERVER_NOT_FOUND")

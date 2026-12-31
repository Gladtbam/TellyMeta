"""Emby 与 Jellyfin 的 Webhook：同一件事由两种服务器发来，程序的反应应当相同。"""

from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from core.database import async_session
from models.events import NotificationEvent as Event
from models.orm import ServerInstance
from repositories.config_repo import ConfigRepository
from services.notification_service import NotificationService
from tests.support import AppEnv
from workers import media_events

EMBY, JELLYFIN = 1, 2
SERVERS = pytest.mark.parametrize("server_id", [EMBY, JELLYFIN])

EMBY_BASE = {
    "Title": "",
    "Date": "2026-12-01T00:00:00Z",
    "Severity": "Info",
    "Server": {"Name": "m", "Id": "srv", "Version": "4.9"},
}
JELLYFIN_BASE = {
    "ServerId": "srv",
    "ServerName": "m",
    "ServerVersion": "10",
    "ServerUrl": "http://jf",
}
EMBY_EPISODE = {
    "Id": "e1",
    "ServerId": "srv",
    "Type": "Episode",
    "Name": "Pilot",
    "SeriesName": "Show",
    "SeriesId": "s1",
    "ParentIndexNumber": 2,
    "IndexNumber": 3,
    "ProviderIds": {"Tvdb": "900"},
}
JELLYFIN_EPISODE = {
    "ItemId": "e1",
    "ItemType": "Episode",
    "Name": "Pilot",
    "SeriesName": "Show",
    "SeriesId": "s1",
    "SeasonNumber": 2,
    "EpisodeNumber": 3,
    "Provider_tvdb": "900",
}
JELLYFIN_USER = {"UserId": "u1", "NotificationUsername": "bob"}

# 事件名称 -> (Emby 的内容, Jellyfin 的内容)
EVENTS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "added": (
        {"Event": "library.new", "Item": EMBY_EPISODE},
        {"NotificationType": "ItemAdded", **JELLYFIN_EPISODE},
    ),
    "deleted": (
        {"Event": "library.deleted", "Item": EMBY_EPISODE},
        {"NotificationType": "ItemDeleted", **JELLYFIN_EPISODE},
    ),
    "task_failed": (
        {"Event": "task.failed", "Title": "Scan", "Description": "disk full"},
        {
            "NotificationType": "TaskCompleted",
            "TaskId": "",
            "TaskName": "Scan",
            "TaskState": "Failed",
            "ResultErrorMessage": "disk full",
        },
    ),
    "test": (
        {"Event": "system.webhooktest", "Title": "hello"},
        {"NotificationType": "Generic", "Name": "hello"},
    ),
    "signed_in": (
        {
            "Event": "user.authenticated",
            "User": {"Id": "u1", "Name": "bob"},
            "DeviceInfo": {"Id": "tv"},
        },
        {
            "NotificationType": "AuthenticationSuccess",
            **JELLYFIN_USER,
            "DeviceId": "tv",
        },
    ),
    "sign_in_failed": (
        {
            "Event": "user.authenticationfailed",
            "DeviceInfo": {"LastUserName": "bob", "IpAddress": "192.0.2.7"},
        },
        {
            "NotificationType": "AuthenticationFailure",
            "Username": "bob",
            "RemoteEndPoint": "192.0.2.7",
        },
    ),
    "played": (
        {
            "Event": "playback.start",
            "Item": EMBY_EPISODE,
            "User": {"Id": "u1", "Name": "bob"},
            "Session": {"Id": "x", "DeviceId": "tv"},
            "PlaybackInfo": {"PlaySessionId": "p1"},
        },
        {
            "NotificationType": "PlaybackStart",
            **JELLYFIN_EPISODE,
            **JELLYFIN_USER,
            "DeviceId": "tv",
            "PlaySessionId": "p1",
            "PlaybackPositionTicks": 0,
            "PlaybackPosition": "0",
            "IsPaused": False,
        },
    ),
}


class MediaServer:
    """只提供影片信息与海报的媒体服务器。"""

    server_name = "影院"

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def get_item_info(self, item_id: str) -> SimpleNamespace:
        self.asked.append(item_id)
        is_series = item_id == "s1"
        return SimpleNamespace(
            Name="Show" if is_series else "Pilot",
            ProductionYear=2020,
            ProviderIds={"Tmdb": "42", "Tvdb": "70"} if is_series else {"Tvdb": "900"},
            RunTimeTicks=None if is_series else 600,
            CommunityRating=8.5 if is_series else 1.0,
            CriticRating=None,
            OfficialRating=None,
            Genres=["Drama"] if is_series else [],
            MediaStreams=None,
            MediaSources=None if is_series else [SimpleNamespace(Size=5)],
        )

    async def get_item_image(self, item_id: str, _kind: str) -> bytes | None:
        return b"poster" if item_id == "s1" else None


class Desk:
    """向程序发送媒体服务器事件，并记录它触发的后续处理。"""

    def __init__(self, env: AppEnv, http: httpx2.AsyncClient) -> None:
        self.env = env
        self.http = http
        self.server = MediaServer()
        self.devices: list[tuple[Any, ...]] = []
        self.translations: list[tuple[Any, ...]] = []

    async def send(self, server_id: int, name: str, **changes: Any) -> None:
        emby, jellyfin = EVENTS[name]
        path, body = (
            ("/webhook/emby", EMBY_BASE | emby)
            if server_id == EMBY
            else ("/webhook/jellyfin", JELLYFIN_BASE | jellyfin)
        )
        response = await self.http.post(
            path, params={"token": f"token-{server_id}"}, json=body | changes
        )
        assert response.status_code == 200, response.text

    @property
    def sent(self) -> list[Any]:
        return [each.payload for each in self.env.notifications]


@pytest.fixture
async def desk(
    env: AppEnv, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> Desk:
    desk = Desk(env, api)
    async with async_session() as session:
        for server_id, kind in ((EMBY, "emby"), (JELLYFIN, "jellyfin")):
            session.add(
                ServerInstance(
                    id=server_id,
                    name=kind,
                    server_type=kind,
                    url=f"http://{kind}",
                    api_key="k",
                    webhook_token=f"token-{server_id}",
                    enable_traffic=True,
                )
            )
        await session.commit()
    env.app.state.media_clients = {EMBY: desk.server, JELLYFIN: desk.server}

    def remember(_app: Any, server_id: int, **ids: Any) -> None:
        desk.devices.append((server_id, *ids.values()))

    async def plan(server_id: int, item_id: str, **_options: Any) -> None:
        desk.translations.append(("add", server_id, item_id))

    async def cancel(server_id: int, item_id: str) -> None:
        desk.translations.append(("cancel", server_id, item_id))

    async def has_targets(_self: Any, _event: Event, **_options: Any) -> bool:
        return True

    monkeypatch.setattr(media_events, "record_traffic_webhook_session", remember)
    monkeypatch.setattr(media_events, "add_translate_media_item", plan)
    monkeypatch.setattr(media_events, "cancel_translate_media_item", cancel)
    monkeypatch.setattr(NotificationService, "has_route_targets", has_targets)
    return desk


@SERVERS
async def test_new_episode_is_described_by_its_series(desk: Desk, server_id: int):
    await desk.send(server_id, "added")
    [payload] = desk.sent
    is_emby = server_id == EMBY
    assert payload.event == (
        Event.EMBY_LIBRARY_NEW if is_emby else Event.JELLYFIN_LIBRARY_NEW
    )
    assert (payload.tmdb_id, payload.tvdb_id) == ("42", "70")
    assert (payload.community_rating, payload.genres) == (8.5, ("Drama",))
    assert (payload.run_time_ticks, payload.size_bytes) == (600, 5)
    assert payload.image == b"poster"
    assert (payload.item_id, payload.media_server_id) == ("e1", "srv")
    assert payload.server_url == ("http://emby" if is_emby else "http://jellyfin")


@SERVERS
async def test_nobody_listening_means_no_lookups(
    desk: Desk, server_id: int, monkeypatch: pytest.MonkeyPatch
):
    async def no_targets(_self: Any, _event: Event, **_options: Any) -> bool:
        return False

    monkeypatch.setattr(NotificationService, "has_route_targets", no_targets)
    await desk.send(server_id, "added")
    assert desk.server.asked == []
    assert desk.sent[0].tvdb_id == "900"  # 仍使用 Webhook 自带的编号


@SERVERS
async def test_translation_follows_the_library(desk: Desk, server_id: int):
    await desk.send(server_id, "added")
    await desk.send(server_id, "deleted")
    assert desk.translations == []

    desk.env.app.state.ai_client = object()
    await desk.send(server_id, "added")
    await desk.send(server_id, "deleted")
    assert desk.translations == [("add", server_id, "e1"), ("cancel", server_id, "e1")]


@SERVERS
async def test_deleted_item_keeps_its_position(desk: Desk, server_id: int):
    await desk.send(server_id, "deleted")
    [payload] = desk.sent
    assert payload.event == Event.MEDIA_LIBRARY_DELETED
    assert (payload.name, payload.series_name) == ("Pilot", "Show")
    assert (payload.season_number, payload.episode_number) == (2, 3)


@SERVERS
async def test_failed_task_and_test_message(desk: Desk, server_id: int):
    await desk.send(server_id, "task_failed")
    await desk.send(server_id, "test")
    failed, test = desk.sent
    assert (failed.task_name, failed.error_message) == ("Scan", "disk full")
    assert (test.event, test.title) == (Event.MEDIA_SYSTEM_TEST, "hello")
    assert test.server_type == ("emby" if server_id == EMBY else "jellyfin")


async def test_finished_task_is_not_reported(desk: Desk):
    done = {"TaskState": "Idle", "ResultStatus": "Completed"}
    await desk.send(JELLYFIN, "task_failed", **done)
    assert desk.sent == []


async def test_failed_subtitle_download_names_the_language(desk: Desk):
    failure = {
        "NotificationType": "SubtitleDownloadFailure",
        "SubtitleLanguage": "zh",
        "Error": "timeout",
    }
    await desk.send(JELLYFIN, "added", **failure)
    [payload] = desk.sent
    assert payload.event == Event.MEDIA_SUBTITLE_FAILED
    assert (payload.language, payload.error_message) == ("zh", "timeout")


@SERVERS
async def test_devices_are_remembered_for_traffic(desk: Desk, server_id: int):
    await desk.send(server_id, "signed_in")
    await desk.send(server_id, "played")
    assert desk.devices == [
        (server_id, "u1", "tv", None),
        (server_id, "u1", "tv", "p1"),
    ]

    ConfigRepository.cache["traffic:enable"] = "false"
    await desk.send(server_id, "played")
    assert len(desk.devices) == 2


@SERVERS
async def test_repeated_login_failures_raise_an_alert(desk: Desk, server_id: int):
    for _ in range(3):
        await desk.send(server_id, "sign_in_failed")
    assert [each.event for each in desk.sent] == [Event.MEDIA_AUTH_RISK]
    assert desk.sent[0].username == "bob"


async def test_removed_server_is_ignored(desk: Desk):
    desk.env.app.state.media_clients = {}
    await desk.send(EMBY, "added")
    assert desk.sent == []

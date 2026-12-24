"""流量与观看时长计量：客户端可控的内容不能让计量失效。"""

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from clients.media_service import ActiveSession
from models.jellyfin_webhook import PlaybackEvent
from models.nginx import Nginx
from repositories.config_repo import ConfigRepository
from services import traffic_service
from services.traffic_service import TrafficService
from services.watch_time.events import normalize_jellyfin_playback_event
from services.watch_time_service import WatchTimeService

QUERY = "?DeviceId=dev&PlaySessionId=ps&api_key=token"


def log_line(url: str, *, agent: bytes = b"Emby", sent: int = 1000) -> bytes:
    entry = {
        "timestamp": "2026-12-23T10:00:00+08:00",
        "server_id": "1",
        "method": "GET",
        "url": url,
        "status": 206,
        "body_bytes_sent": sent,
        "http_user_agent": "AGENT",
    }
    return b"<190>nginx: " + json.dumps(entry).encode().replace(b"AGENT", agent)


@pytest.fixture
def meter(monkeypatch: pytest.MonkeyPatch) -> TrafficService:
    monkeypatch.setitem(ConfigRepository.cache, "traffic:enable", "true")
    app: Any = SimpleNamespace(state=SimpleNamespace(media_clients={}))
    service = TrafficService(app=app)
    server = SimpleNamespace(id=1, name="Emby", is_enabled=True, enable_traffic=True)
    monkeypatch.setattr(service, "_resolve_server", AsyncMock(return_value=server))
    service.record_webhook_session(
        1, media_user_id="u1", device_id="dev", play_session_id="ps"
    )
    return service


@pytest.mark.parametrize(
    "line",
    [
        log_line(f"/emby/videos/1/original.mkv{QUERY}"),
        log_line(f"/emby/videos/1/original.mkv{QUERY}", agent=b"Emby\xff"),
        log_line(f"/videos/1/stream{QUERY}", agent="小米电视".encode("gbk")),
        log_line(f"/mediabrowser/Videos/1/original.mkv{QUERY}"),
        log_line(f"/emby/%76ideos/1/original%2Emkv{QUERY}"),
        log_line(f"/emby/Sync/JobItems/9/File{QUERY}"),
    ],
)
async def test_every_way_to_fetch_a_video_is_counted(
    meter: TrafficService, line: bytes
):
    await meter.process_datagram(line)
    assert meter.pending_bytes_total == 1000


@pytest.mark.parametrize(
    "path", ["/Items/1/Images/Primary", "/web/index.html", "/Sync/JobItems/9/Images/1"]
)
def test_other_requests_are_not_counted(path: str):
    line = log_line(path + QUERY)
    assert not Nginx.model_validate_json(line[line.index(b"{") :]).is_media_stream


async def test_unattributed_traffic_is_reported(
    meter: TrafficService, monkeypatch: pytest.MonkeyPatch
):
    warnings: list[Any] = []
    logger = SimpleNamespace(warning=lambda *args: warnings.append(args[1:]))
    monkeypatch.setattr(traffic_service, "logger", logger)
    half = traffic_service._UNATTRIBUTED_LOG_BYTES // 2
    for _ in range(3):
        await meter.process_datagram(log_line("/videos/1/stream", sent=half))
    assert warnings == [("Emby", "1.00 GiB")]
    assert meter.pending_bytes_total == 0


def test_long_device_id_fits_the_column():
    """Jellyfin 网页端的设备 ID 超过列宽，PostgreSQL 会拒绝写入，整段观看都不计时。"""
    device_id = "TW96aWxsYS81LjAg" * 12
    event = PlaybackEvent.model_construct(
        notification_type="PlaybackStart",
        user_id="u1",
        item_id="i1",
        session_id=None,
        device_id=device_id,
        playback_position_ticks=0,
        is_paused=False,
    )
    playback = normalize_jellyfin_playback_event(event)
    assert playback is not None
    assert len(playback.session_key) <= 128

    # 对账时仍能与服务器上的会话对应
    live = ActiveSession.__new__(ActiveSession)
    for name, value in {
        "session_id": "s1",
        "play_session_id": None,
        "device_id": device_id,
    }.items():
        object.__setattr__(live, name, value)
    saved: Any = SimpleNamespace(session_key=playback.session_key, play_session_id=None)
    index = WatchTimeService._index_live_sessions([live])
    assert WatchTimeService._match_live_session(saved, index) is live

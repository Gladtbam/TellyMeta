"""Sonarr 与 Radarr 的通知和告警不得暴露服务器上的路径。"""

from pathlib import Path
from typing import Any

import httpx2
import pytest

from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from repositories.config_repo import ConfigRepository
from services.notification_renderer import (
    ExternalServerErrorPayload,
    NotificationRenderer,
)
from services.notification_renderer.paths import file_name, hide_paths
from tests.support import AppEnv
from workers.mkv_worker import _notify_admin_mkv_failure
from workers.nfo_worker import _emit_nfo_failure

REMOTE = "/srv/secret/media"
LOCAL = "/mnt/hidden/library"

type Json = dict[str, Any]


def media_file(folder: str, relative: str, **fields: Any) -> Json:
    return {
        "id": 1,
        "relativePath": relative,
        "path": f"{folder}/{relative}",
        "sourcePath": f"/srv/secret/downloads/{relative}",
        "recycleBinPath": "/srv/secret/recycle",
        "quality": "WEBDL-1080p",
        "qualityVersion": 1,
        "size": 1024,
        "dateAdded": "2027-01-01T00:00:00Z",
        **fields,
    }


def renamed(folder: str, before: str, after: str) -> Json:
    return media_file(
        folder, after, previousRelativePath=before, previousPath=f"{folder}/{before}"
    )


SHOW = f"{REMOTE}/tv/Show"
MOVIE = f"{REMOTE}/movies/Film (2026)"
SERIES = {"id": 1, "title": "Show", "path": SHOW, "year": 2026}
FILM = {"id": 1, "title": "Film", "folderPath": MOVIE, "year": 2026}
EPISODE = {"id": 1, "episodeNumber": 1, "seasonNumber": 1, "title": "Pilot"}
HEALTH = {"level": "error", "type": "RootFolderCheck"}
MANUAL = {
    "downloadInfo": {
        "title": "Show.S01E01",
        "quality": "WEBDL-1080p",
        "qualityVersion": 1,
        "size": 1024,
    },
    "downloadStatusMessages": [
        {
            "title": "Show.S01E01.mkv",
            "messages": [f"No files found are eligible for import in {REMOTE}/x/Show"],
        }
    ],
}


@pytest.fixture
async def arr(env: AppEnv, api: httpx2.AsyncClient) -> Any:
    """接入一台 Sonarr 与一台 Radarr，返回发送 Webhook 并取得通知文字的函数。"""
    for kind, client_type in (("sonarr", SonarrClient), ("radarr", RadarrClient)):
        server_id = await env.add_server(name=kind, server_type=kind)
        getattr(env.app.state, f"{kind}_clients")[server_id] = client_type(
            httpx2.AsyncClient(base_url="http://arr.test"),
            "key",
            server_name=kind,
            path_mappings={f"{REMOTE}/": f"{LOCAL}/"},
        )

    async def send(kind: str, event: str, **fields: Any) -> list[str]:
        response = await api.post(
            f"/webhook/{kind}",
            headers={"X-Webhook-Token": f"{kind}-token"},
            json={"eventType": event, **fields},
        )
        assert response.is_success, response.text
        return sent_texts(env)

    return send


def sent_texts(env: AppEnv) -> list[str]:
    """取出全部通知的标题、正文与站内摘要，并确认没有路径。"""
    texts = []
    for item in env.notifications:
        rendered = NotificationRenderer.render(item.payload)
        parts = (rendered.title, rendered.telegram_html, rendered.plain_summary)
        texts.append("\n".join(parts))
    env.notifications.clear()
    for word in ("srv", "secret", "mnt", "hidden", "library", "recycle"):
        assert not any(word in text for text in texts), texts
    return texts


@pytest.mark.parametrize(
    ("kind", "event", "fields", "shown"),
    [
        ("sonarr", "SeriesAdd", {"series": SERIES}, "Show"),
        ("radarr", "MovieAdded", {"movie": FILM, "addMethod": "manual"}, "Film"),
        (
            "sonarr",
            "Download",
            {
                "series": SERIES,
                "episodes": [EPISODE],
                "episodeFile": media_file(SHOW, "Season 01/Show.S01E01.mp4"),
            },
            "Pilot",
        ),
        (
            "radarr",
            "Download",
            {"movie": FILM, "movieFile": media_file(MOVIE, "Film.mp4")},
            "Film",
        ),
        (
            "sonarr",
            "EpisodeFileDelete",
            {
                "series": SERIES,
                "episodes": [EPISODE],
                "episodeFile": media_file(SHOW, "Season 01/Show.S01E01.mkv"),
                "deleteReason": "manual",
            },
            "<code>Show.S01E01.mkv</code>",
        ),
        (
            "radarr",
            "MovieFileDelete",
            {
                "movie": FILM,
                # 没有相对路径时改用完整路径，同样只能显示文件名
                "movieFile": media_file(MOVIE, "Film.mkv", relativePath=""),
                "deleteReason": "manual",
            },
            "<code>Film.mkv</code>",
        ),
        ("sonarr", "SeriesDelete", {"series": SERIES, "deletedFiles": True}, "Show"),
        ("radarr", "MovieDelete", {"movie": FILM, "deletedFiles": True}, "Film"),
        (
            "sonarr",
            "Rename",
            {
                "series": SERIES,
                "renamedEpisodeFiles": [
                    renamed(SHOW, "Season 1/old.mkv", "Season 01/new.mkv")
                ],
            },
            "• <code>old.mkv</code> ➔ <code>new.mkv</code>",
        ),
        (
            "radarr",
            "Rename",
            {
                "movie": FILM,
                "renamedMovieFiles": [renamed(MOVIE, "a/Film.mkv", "b/Film.mkv")],
            },
            "• <code>Film.mkv</code></blockquote>",
        ),
        (
            "sonarr",
            "Health",
            {**HEALTH, "message": f"Missing root folder: {REMOTE}/tv/"},
            "Missing root folder: …/tv<",
        ),
        (
            "radarr",
            "HealthRestored",
            {**HEALTH, "message": f"Missing root folder: {REMOTE}/movies"},
            "Missing root folder: …/movies<",
        ),
        ("sonarr", "ManualInteractionRequired", MANUAL, "import in …/Show"),
        ("radarr", "ManualInteractionRequired", MANUAL, "import in …/Show"),
    ],
)
async def test_notices_hide_server_paths(
    arr: Any, kind: str, event: str, fields: Json, shown: str
):
    (text,) = await arr(kind, event, **fields)
    assert shown in text, text


async def test_unmapped_file_alert_hides_path(arr: Any):
    """映射缺失的告警仍要能看出是哪个文件，完整路径只写入日志。"""
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_MKV_PROCESS] = "true"
    folder = "/srv/secret/other/Film"
    movie = {**FILM, "folderPath": folder}
    file = media_file(folder, "Film.mkv")
    texts = await arr("radarr", "Download", movie=movie, movieFile=file)
    (alert,) = [text for text in texts if "未映射" in text]
    assert "文件: <code>Film.mkv</code>" in alert
    assert "…/Film.mkv" in alert and "程序日志" in alert


async def test_processing_failures_hide_path(env: AppEnv):
    video = Path(f"{LOCAL}/Film (2026)/Film.mkv")
    reason = f"目标文件不存在（请检查路径映射）: {video}"
    await _notify_admin_mkv_failure(env.app, video, reason)
    (text,) = sent_texts(env)
    assert "MKV 处理失败：Film.mkv" in text and "映射）: …/Film.mkv" in text

    denied = PermissionError(13, "Permission denied", f"{LOCAL}/Show/tvshow.nfo")
    await _emit_nfo_failure(
        target_path=f"{LOCAL}/Show/tvshow.nfo", nfo_kind="tvshow", error=denied
    )
    (text,) = sent_texts(env)
    assert "<code>Show/tvshow.nfo</code>" in text, "只写 tvshow.nfo 看不出是哪一部"
    assert "Permission denied: '…/tvshow.nfo'" in text

    await _emit_nfo_failure(
        target_path=f"{LOCAL}/Show", nfo_kind="episode", error="目录不可访问"
    )
    (text,) = sent_texts(env)
    assert "<code>…/Show</code>" in text


def test_service_error_hides_path():
    """Sonarr 出错时的返回内容可能带有它正在读写的路径。"""
    rendered = NotificationRenderer.render(
        ExternalServerErrorPayload(
            server_name="Sonarr",
            server_type="sonarr",
            operation="GET /api/v3/series",
            error_message=f"HTTP 500: Access to the path '{REMOTE}/tv' is denied.",
        )
    )
    assert "Access to the path '…/tv' is denied." in rendered.plain_summary
    assert "GET /api/v3/series" in rendered.plain_summary


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Missing: /data/TV Shows/Anime", "Missing: …/Anime"),
        ("Missing: /data/a b/tv | /mnt/movies/", "Missing: …/tv | …/movies"),
        ("move /a/b c/d.mkv to /e/f g/h.mkv", "move …/d.mkv to …/h.mkv"),
        ("'/data/Bob's Media/tv' is denied", "'…/tv' is denied"),
        ("in /downloads/ but check this and/or that", None),
        ("import in \\\\nas\\share\\tv\\Show", "import in …/Show"),
        ("Path 'D:\\媒体\\剧集\\Show' exists", "Path '…/Show' exists"),
        ("目录/data/media/tv不存在", "目录…/tv不存在"),
    ],
)
def test_absolute_paths_are_shortened(text: str, expected: str | None):
    if expected is None:
        expected = text.replace("/downloads/", "…/downloads")
    assert hide_paths(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "see https://wiki.servarr.com/sonarr/system#root",
        "1080p/2160p and/or HTTP/1.1, 2027/01/01",
        "动作/冒险/科幻",
        "Fate/Zero",
        "a / b",
        "",
    ],
)
def test_other_slashes_are_kept(text: str):
    assert hide_paths(text) == text


def test_file_name():
    assert file_name("Season 01/a.mkv") == "a.mkv"
    assert file_name("D:\\剧集\\a.mkv") == "a.mkv"
    assert file_name("/data/Show/tvshow.nfo", parents=1) == "Show/tvshow.nfo"
    assert file_name("") == ""

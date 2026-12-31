"""上传字幕：只有真正的字幕能写入媒体库，恶意压缩包和超量上传都要拒绝。"""

import asyncio
import io
import struct
import time
import zipfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from core.database import async_session
from core.time_utils import utc_now
from models.orm import LibraryBinding
from models.radarr import MovieResource
from models.sonarr import EpisodeResource, SeriesResource
from services import subtitle_quota
from services.subtitle_content import is_subtitle_content
from tests.support import AppEnv, login

ADMIN, USER, OTHER = 1, 11, 12
MB = 1024 * 1024
SRT = "1\n00:00:01,000 --> 00:00:02,000\n你好\n"
ASS = "[Script Info]\nTitle: x\n\n[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,,你好\n"


CUE = SRT.encode() + b"\n"
LONG_SRT = CUE * (MB // len(CUE))
# ASS 内嵌字体：每行 80 个字符，中间没有时间轴
FONT = b"[Fonts]\nfontname: a.ttf\n" + (b"M!`" * 27)[:80].join([b"", b"\n"]) * 9000


def pgs(kind: int = 0x80, body: bytes = b"") -> bytes:
    """蓝光图形字幕中的一个分段。"""
    return b"PG" + bytes(8) + bytes([kind]) + len(body).to_bytes(2) + body


def vobsub(stream: int = 0xBD, *, fill: bytes = b"\xff") -> bytes:
    """DVD 图形字幕中的一个扇区：包头、数据包与末尾的填充。"""
    pack = b"\x00\x00\x01\xba\x44" + bytes(9)
    packet = b"\x00\x00\x01" + bytes([stream]) + (100).to_bytes(2) + b"\x20" * 100
    return (pack + packet).ljust(2048, fill)


def make_zip(*files: tuple[str | zipfile.ZipInfo, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files:
            archive.writestr(name, data)
    return buffer.getvalue()


def patch(data: bytes, offset: int, value: int, *, size: str = "<L") -> bytes:
    """修改压缩包目录中每个条目的字段，用来谎报大小或标记加密。"""
    result = bytearray(data)
    index = result.find(b"PK\x01\x02")
    while index != -1:
        struct.pack_into(size, result, index + offset, value)
        index = result.find(b"PK\x01\x02", index + 4)
    return bytes(result)


class Uploader:
    """通过小程序接口发起上传，并在模拟的私聊中发送压缩包。"""

    def __init__(self, env: AppEnv, http: httpx2.AsyncClient, library: Path) -> None:
        self.env, self.http, self.library = env, http, library
        self.server_id = 0
        self.reply = ""
        self.archive = b""
        self.file_name = ""

    async def setup(self) -> None:
        self.server_id, _ = await self.env.add_media_server("jellyfin")
        for user_id in (ADMIN, USER, OTHER):
            await self.env.add_account(user_id, self.server_id, f"m{user_id}")
        state = self.env.app.state
        for kind in ("sonarr", "radarr"):
            arr_id = await self.env.add_server(name=kind, server_type=kind)
            getattr(state, f"{kind}_clients")[arr_id] = self
            async with async_session() as session:
                session.add(
                    LibraryBinding(
                        library_name=kind,
                        arr_id=arr_id,
                        media_id=self.server_id,
                        quality_profile_id=1,
                        root_folder="/",
                    )
                )
                await session.commit()
        self.env.telegram.client.conversation = self._conversation

    # --- 模拟 Sonarr 与 Radarr ---
    async def get_series_by_tvdb(self, _tvdb_id: int) -> SeriesResource:
        return SeriesResource(id=1, title="剧集")

    async def get_episode_by_series_id(self, _series_id: int) -> list[EpisodeResource]:
        return [
            EpisodeResource.model_validate(
                {
                    "seasonNumber": 1,
                    "episodeNumber": number,
                    "hasFile": True,
                    "episodeFile": {"path": str(self.library / f"S01E0{number}.mkv")},
                }
            )
            for number in (1, 2)
        ]

    async def get_movie_by_tmdb(self, _tmdb_id: int) -> MovieResource:
        path = str(self.library / "Movie.mkv")
        return MovieResource.model_validate(
            {"id": 1, "title": "电影", "hasFile": True, "movieFile": {"path": path}}
        )

    # --- 模拟私聊 ---
    @asynccontextmanager
    async def _conversation(self, *_: Any, **__: Any):
        async def edit(text: str) -> Any:
            # 与 Telegram 相同的长度上限
            assert len(text) <= 4096
            self.reply = text
            return message

        async def download(file: str) -> str:
            await asyncio.to_thread(Path(file).write_bytes, self.archive)
            return file

        async def send_message(text: str) -> Any:
            return message

        async def delete() -> None:
            return None

        async def get_response() -> Any:
            info = SimpleNamespace(name=self.file_name, size=len(self.archive))
            return SimpleNamespace(
                text="", file=info, download_media=download, delete=delete
            )

        message = SimpleNamespace(edit=edit)
        yield SimpleNamespace(send_message=send_message, get_response=get_response)

    async def send(
        self, archive: bytes, *, name: str = "tvdb-1.zip", user_id: int = USER
    ) -> str:
        """上传压缩包并返回用户最后看到的提示。"""
        self.archive, self.file_name, self.reply = archive, name, ""
        response = await self.http.post(
            f"/api/miniapp/tools/{self.server_id}/upload_subtitle",
            headers=login(user_id),
        )
        assert response.status_code == 200, response.text
        body = response.json()
        if not body["success"]:
            return body["message"]
        await self.env.settle()
        return self.reply

    async def set_limits(self, uploads: int, megabytes: int) -> httpx2.Response:
        return await self.http.post(
            "/api/settings/system/subtitles",
            json={"subtitle_daily_uploads": uploads, "subtitle_daily_mb": megabytes},
            headers=login(ADMIN),
        )

    def files(self) -> set[str]:
        return {path.name for path in self.library.iterdir()}


@pytest.fixture
async def uploader(env: AppEnv, api: Any, tmp_path: Path) -> Uploader:
    library = tmp_path / "library"
    library.mkdir()
    result = Uploader(env, api, library)
    await result.setup()
    return result


async def test_subtitles_with_and_without_a_language_are_written(uploader: Uploader):
    """没有语言代码时曾被误报为不支持的格式。"""
    reply = await uploader.send(
        make_zip(("S01E01.ass", ASS), ("第2集.S1E2.组.zh-Hans.srt", SRT))
    )
    assert "字幕处理成功" in reply
    assert "字幕处理成功" in await uploader.send(
        make_zip(("电影.srt", SRT)), name="tmdb-1.zip"
    )
    assert uploader.files() == {"S01E01.ass", "S01E02.组.zh-Hans.srt", "Movie.srt"}


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("a.srt", SRT.encode()),
        ("a.srt", SRT.encode("utf-16")),
        ("a.srt", SRT.encode("gbk")),
        ("a.srt", b"\xef\xbb\xbf" + SRT.encode()),
        ("a.srt", b"1\r\n0:00:01.5-->0:00:02.5\r\nhi"),
        ("a.srt", SRT.encode() + b"\x1a"),
        ("a.srt", LONG_SRT),
        ("a.srt", LONG_SRT.decode().encode("utf-16")),
        ("a.vtt", b"\xef\xbb\xbfWEBVTT\n\n00:01.000 --> 00:02.000\nhi"),
        ("a.ass", ASS.encode()),
        ("a.ass", ASS.encode("utf-16")),
        ("a.ass", ASS.encode() + FONT),
        ("a.ass", b"[Script Info]\n" + FONT + ASS.encode()),
        ("a.ssa", b"; comment\r\n[script info]\r\n" + ASS.encode()),
        ("a.sub", b"{0}{25}hello"),
        ("a.sub", b"[INFORMATION]\n00:00:01.00,00:00:02.00\nhello"),
        ("a.sub", vobsub() * 3),
        ("a.sub", vobsub(0xBE, fill=b"\0") + vobsub() + b"\0\0\1\xb9"),
        ("a.idx", b"# VobSub index file, v7\ntimestamp: 00:00:01:000, filepos: 0"),
        ("a.sup", pgs(0x16, b"\1" * 11) + pgs(0x15, b"\2" * 300) + pgs()),
    ],
)
def test_common_subtitle_formats_are_recognized(tmp_path: Path, name: str, data: bytes):
    path = tmp_path / name
    path.write_bytes(data)
    assert is_subtitle_content(path)


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("a.ass", b"\x7fELF" + b"\x01" * 3000),
        ("a.ass", b"\0" * MB),
        ("a.srt", b""),
        ("a.srt", b"#!/bin/sh\nrm -rf / # 10:20 --> x\n"),
        ("a.srt", b"PG\x00\x01"),
        ("a.vtt", b"<html><script>alert(1)</script></html>"),
        ("a.srt", FONT),
        ("a.sup", b""),
        ("a.sup", b"PK\x03\x04"),
        ("a.vtt", b"WEBVTT\n\nNOTE empty"),
        # 开头是真字幕，后面夹带其他数据
        ("a.srt", SRT.encode() + b"\x7fELF" + b"\1" * 3000),
        ("a.srt", LONG_SRT + bytes(range(256)) * 20),
        ("a.srt", LONG_SRT + b"text " * MB),
        ("a.srt", LONG_SRT + b"text " * MB + LONG_SRT),
        ("a.srt", (SRT + "文字" * MB).encode("utf-16")),
        ("a.sup", pgs() + b"junk" * 9),
        ("a.sup", pgs() + pgs(0x99)),
        ("a.sup", pgs(0x15, b"\2" * 300)[:-1]),
        ("a.sub", vobsub() + b"junk" * 900),
        ("a.sub", vobsub() + bytes(4096)),
        ("a.sub", vobsub(fill=b"x")),
        # 视频改名为图形字幕
        ("a.sub", vobsub(0xE0)),
    ],
)
def test_other_content_is_not_a_subtitle(tmp_path: Path, name: str, data: bytes):
    path = tmp_path / name
    path.write_bytes(data)
    assert not is_subtitle_content(path)


@pytest.mark.parametrize("unit", ["1", "11:", " ", "11       ", "{1\n", "timestamp:"])
def test_content_check_stays_fast_on_crafted_text(tmp_path: Path, unit: str):
    path = tmp_path / "a.srt"
    # 每一段的末尾才有时间轴，迫使整个文件都要查一遍
    size = 256 * 1024 - len(CUE) - 1
    window = (unit.encode() * size)[:size] + b"\n" + CUE
    path.write_bytes(window * 4)
    started = time.perf_counter()
    assert is_subtitle_content(path)
    assert time.perf_counter() - started < 0.5


async def test_files_that_are_not_subtitles_are_not_written(uploader: Uploader):
    reply = await uploader.send(
        make_zip(("S01E01.zh.ass", b"\x7fELF" + b"\1" * 99), ("S01E02.zh.ass", ASS))
    )
    assert "S01E01.zh.ass: 内容不是有效的字幕" in reply
    assert "内容不是有效的字幕" in await uploader.send(
        make_zip(("电影.zh.srt", "text")), name="tmdb-1.zip"
    )
    assert uploader.files() == {"S01E02.zh.ass"}


def link(name: str) -> zipfile.ZipInfo:
    entry = zipfile.ZipInfo(name)
    entry.create_system, entry.external_attr = 3, 0o120777 << 16
    return entry


def corrupted() -> bytes:
    """压缩数据的第一个字节无效，解压时报错而不是校验失败。"""
    name = "S01E01.zh.ass"
    data = bytearray(make_zip((name, ASS * 50)))
    data[30 + len(name)] = 0xFF
    return bytes(data)


ZEROS = b"\0" * (12 * MB)


@pytest.mark.parametrize(
    ("archive", "reason"),
    [
        (lambda: make_zip(("../../S01E01.zh.ass", ASS)), "不安全的文件路径"),
        (lambda: make_zip(("..\\..\\S01E01.zh.ass", ASS)), "不安全的文件路径"),
        (lambda: make_zip(("/etc/S01E01.zh.ass", ASS)), "不安全的文件路径"),
        (lambda: make_zip((link("S01E01.zh.ass"), "/etc/passwd")), "不是有效的字幕"),
        (lambda: make_zip(("S01E01.zh.ass", b"\0" * (21 * MB))), "过大"),
        (lambda: make_zip(*[(f"S01E01.{n}.ass", ZEROS) for n in range(5)]), "总大小"),
        (lambda: patch(make_zip(("S01E01.zh.ass", ZEROS)), 24, 100), "已损坏"),
        (lambda: patch(make_zip(("S01E01.zh.ass", ASS)), 8, 1, size="<H"), "加密"),
        (lambda: make_zip(*[(f"S01E01.{n}.ass", ASS) for n in range(501)]), "过多"),
        (corrupted, "已损坏"),
        (lambda: b"not a zip", "已损坏"),
    ],
)
async def test_malicious_archives_are_rejected(
    uploader: Uploader, archive: Callable[[], bytes], reason: str
):
    assert reason in await uploader.send(archive())
    assert uploader.files() == set()


async def test_existing_files_are_never_overwritten(uploader: Uploader):
    (uploader.library / "S01E01.zh.ass").write_text("original", encoding="utf-8")
    reply = await uploader.send(make_zip(("S01E01.zh.ass", ASS)))
    assert "已存在文件" in reply
    assert (uploader.library / "S01E01.zh.ass").read_text() == "original"


async def test_long_failure_lists_fit_in_one_message(uploader: Uploader):
    """失败文件很多时，提示曾超过 Telegram 的长度上限而变成未知错误。"""
    names = [f"S01E{n}.{'名' * 40}.ass" for n in range(100, 400)]
    reply = await uploader.send(make_zip(*[(name, ASS) for name in names]))
    assert "上传失败" in reply and "共 300 个失败/跳过原因" in reply


async def test_daily_upload_count_is_limited_per_user(
    uploader: Uploader, monkeypatch: pytest.MonkeyPatch
):
    assert (await uploader.set_limits(2, 0)).status_code == 200
    archive = make_zip(("S01E01.ass", ASS))
    assert "字幕处理成功" in await uploader.send(archive)
    # 没有写入的上传也计入次数
    assert "文件名格式错误" in await uploader.send(archive, name="剧集.zip")
    assert "达到每日上限" in await uploader.send(archive)

    # 其他用户与 Bot 管理员不受影响
    assert "已存在文件" in await uploader.send(archive, user_id=OTHER)
    for _ in range(3):
        assert "已存在文件" in await uploader.send(archive, user_id=ADMIN)

    # 第二天重新计算
    tomorrow = subtitle_quota.local_today(utc_now() + timedelta(days=1))
    monkeypatch.setattr(subtitle_quota, "local_today", lambda: tomorrow)
    assert "已存在文件" in await uploader.send(archive)


async def test_daily_written_size_is_limited(uploader: Uploader):
    assert (await uploader.set_limits(0, 2)).status_code == 200

    def subtitle(name: str, megabytes: float) -> bytes:
        return make_zip((name, (LONG_SRT * 2)[: int(megabytes * MB)]))

    assert "字幕处理成功" in await uploader.send(subtitle("S01E01.a.ass", 1.5))
    assert "超过今天剩余的" in await uploader.send(subtitle("S01E01.b.ass", 1.5))
    # 同名文件没有写入，不占用大小额度
    assert "已存在文件" in await uploader.send(subtitle("S01E01.a.ass", 0.4))
    assert "字幕处理成功" in await uploader.send(subtitle("S01E01.c.ass", 0.4))
    assert uploader.files() == {"S01E01.a.ass", "S01E01.c.ass"}


async def test_zero_means_unlimited_and_settings_are_saved(uploader: Uploader):
    assert (await uploader.set_limits(0, 0)).status_code == 200
    for number in range(25):
        archive = make_zip((f"S01E01.{number}.ass", ASS))
        assert "字幕处理成功" in await uploader.send(archive)

    assert (await uploader.set_limits(7, 30)).status_code == 200
    system = await uploader.http.get("/api/settings/system", headers=login(ADMIN))
    assert system.json()["subtitle_daily_uploads"] == 7
    assert system.json()["subtitle_daily_mb"] == 30
    for limits in ((-1, 5), (5, -1), (1001, 5)):
        assert (await uploader.set_limits(*limits)).status_code == 422
    denied = await uploader.http.post(
        "/api/settings/system/subtitles",
        json={"subtitle_daily_uploads": 0, "subtitle_daily_mb": 0},
        headers=login(USER),
    )
    assert denied.status_code == 403


@pytest.mark.parametrize(
    "fields",
    [
        {"is_banned": True},
        {"is_admin_suspended": True},
        {"is_traffic_suspended": True},
        {"security_locked_at": utc_now()},
        {"expires_at": utc_now() - timedelta(minutes=1)},
    ],
)
async def test_unavailable_accounts_cannot_upload(
    uploader: Uploader, fields: dict[str, Any]
):
    archive = make_zip(("S01E01.ass", ASS))
    await uploader.env.update_account(USER, uploader.server_id, **fields)
    assert "已停用或过期" in await uploader.send(archive)
    assert uploader.files() == set()

    # 绑定的服务器管理员账号没有有效期
    if "expires_at" in fields:
        await uploader.env.update_account(USER, uploader.server_id, is_admin_bound=True)
        assert "字幕处理成功" in await uploader.send(archive)

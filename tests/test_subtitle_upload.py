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
from sqlalchemy.exc import OperationalError

from core.database import async_session
from core.time_utils import utc_now
from models.orm import LibraryBinding
from models.radarr import MovieResource
from models.sonarr import EpisodeResource, SeriesResource
from repositories.subtitle_repo import SubtitleUploadRepository
from services import subtitle_quota
from services.subtitle_content import SUBTITLE_EXTENSIONS, detect_subtitle_format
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
        self.intro = ""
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
            self.intro = text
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

    async def save_settings(
        self, *, user_id: int = ADMIN, **changes: Any
    ) -> httpx2.Response:
        settings = {
            "subtitle_formats": ["ass", "srt", "vtt", "sub", "sup"],
            "subtitle_daily_uploads": 20,
            "subtitle_daily_mb": 200,
        }
        return await self.http.post(
            "/api/settings/system/subtitles",
            json=settings | changes,
            headers=login(user_id),
        )

    async def set_limits(self, uploads: int, megabytes: int) -> httpx2.Response:
        return await self.save_settings(
            subtitle_daily_uploads=uploads, subtitle_daily_mb=megabytes
        )

    async def allow(self, *formats: str) -> httpx2.Response:
        return await self.save_settings(subtitle_formats=formats)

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
        ("a.ass", b"Dialogue: 0,0:00:01.00,0:00:02.00,,hi"),
        ("a.ass", ASS.encode() + FONT),
        ("a.ass", b"[Script Info]\n" + FONT + ASS.encode()),
        ("a.ssa", b"; comment\r\n[script info]\r\n" + ASS.encode()),
        ("a.vtt", "WEBVTT\n\n00:01.000 --> 00:02.000\nhi".encode("utf-16")),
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
    assert detect_subtitle_format(path) == SUBTITLE_EXTENSIONS[path.suffix]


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
        ("a.ass", b"[Script Info]\n" + FONT),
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
    assert detect_subtitle_format(path) is None


@pytest.mark.parametrize("unit", ["1", "11:", " ", "11       ", "{1\n", "timestamp:"])
def test_content_check_stays_fast_on_crafted_text(tmp_path: Path, unit: str):
    path = tmp_path / "a.srt"
    # 每一段的末尾才有时间轴，迫使整个文件都要查一遍
    size = 256 * 1024 - len(CUE) - 1
    window = (unit.encode() * size)[:size] + b"\n" + CUE
    path.write_bytes(window * 4)
    started = time.perf_counter()
    assert detect_subtitle_format(path)
    # 正常约 0.1 秒；逐字回溯会慢上几十倍，留出余量避免慢的机器误报
    assert time.perf_counter() - started < 3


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


async def test_users_can_replace_their_own_subtitles(uploader: Uploader):
    subtitle = uploader.library / "S01E01.zh.ass"
    assert "替换" not in await uploader.send(make_zip(("S01E01.zh.ass", ASS)))
    for text in (ASS + "第二版", ASS + "第三版"):
        archive = make_zip(("S01E01.zh.ass", text), ("S01E02.zh.ass", text))
        reply = await uploader.send(archive)
        assert subtitle.read_text(encoding="utf-8") == text
        assert "字幕处理成功" in reply
    assert "成功写入: 2 个文件（其中替换 2 个）" in reply
    assert uploader.files() == {"S01E01.zh.ass", "S01E02.zh.ass"}
    assert "会替换您自己传的那一份" in uploader.intro


async def test_other_peoples_subtitles_cannot_be_replaced(uploader: Uploader):
    original = uploader.library / "S01E01.zh.ass"
    original.write_text("original", encoding="utf-8")
    await uploader.send(make_zip(("S01E02.zh.ass", ASS)))

    archive = make_zip(
        ("S01E01.zh.ass", SRT), ("S01E02.zh.ass", SRT), ("S01E02.en.ass", SRT)
    )
    for _ in range(2):
        reply = await uploader.send(archive, user_id=OTHER)
        assert "已存在文件 S01E01.zh.ass，没有您的上传记录，不能替换" in reply
        assert "已存在文件 S01E02.zh.ass，没有您的上传记录，不能替换" in reply
    # 媒体库原有的字幕，用户自己也不能替换
    assert "S01E01.zh.ass，没有您的上传记录" in await uploader.send(archive)
    assert original.read_text(encoding="utf-8") == "original"
    assert (uploader.library / "S01E02.en.ass").read_text(encoding="utf-8") == SRT


async def test_subtitles_changed_on_the_server_cannot_be_replaced(uploader: Uploader):
    subtitle = uploader.library / "S01E01.ass"
    await uploader.send(make_zip(("S01E01.ass", ASS)))
    subtitle.write_text("管理员修正过", encoding="utf-8")
    reply = await uploader.send(make_zip(("S01E01.ass", SRT)))
    assert "已存在文件 S01E01.ass，上传后被改动过，不能替换" in reply
    assert subtitle.read_text(encoding="utf-8") == "管理员修正过"


async def test_admins_can_replace_any_subtitle_and_keep_it(uploader: Uploader):
    def read(name: str) -> str:
        return (uploader.library / name).read_text(encoding="utf-8")

    (uploader.library / "S01E01.old.ass").write_text("original", encoding="utf-8")
    await uploader.send(make_zip(("S01E01.user.ass", ASS), ("S01E01.edited.ass", ASS)))
    (uploader.library / "S01E01.edited.ass").write_text("edited", encoding="utf-8")

    names = ["S01E01.old.ass", "S01E01.user.ass", "S01E01.edited.ass"]
    archive = make_zip(*[(name, SRT) for name in (*names, "S01E01.new.ass")])
    reply = await uploader.send(archive, user_id=ADMIN)
    assert "成功写入: 4 个文件" in reply
    assert "（其中替换 3 个，包括 3 个不是您上传或被改动过的）" in reply
    assert [read(name) for name in names] == [SRT] * 3
    assert "不论是谁传的" in uploader.intro

    # 再次替换时，这些已经是管理员自己的
    reply = await uploader.send(archive, user_id=ADMIN)
    assert "（其中替换 4 个）" in reply

    # 原来的上传者不能再换回去
    reply = await uploader.send(make_zip(("S01E01.user.ass", ASS)))
    assert "没有您的上传记录，不能替换" in reply
    assert read("S01E01.user.ass") == SRT


async def test_the_last_uploader_owns_a_deleted_and_reuploaded_file(uploader: Uploader):
    subtitle = uploader.library / "S01E01.ass"
    archive = make_zip(("S01E01.ass", ASS))
    await uploader.send(archive)
    subtitle.unlink()
    assert "字幕处理成功" in await uploader.send(archive, user_id=OTHER)
    # 内容与自己当初上传的相同，但现在这份属于另一名用户
    assert "没有您的上传记录" in await uploader.send(make_zip(("S01E01.ass", SRT)))
    assert "其中替换 1 个" in await uploader.send(archive, user_id=OTHER)


async def test_failed_replacement_keeps_the_original(
    uploader: Uploader, monkeypatch: pytest.MonkeyPatch
):
    await uploader.send(make_zip(("S01E01.ass", ASS)))

    def disk_full(_src: Path, dst: Path) -> None:
        dst.write_text("half", encoding="utf-8")
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr("services.subtitle_writer.shutil.copyfile", disk_full)
        reply = await uploader.send(make_zip(("S01E01.ass", SRT), ("S01E02.ass", SRT)))
    assert "文件写入失败: No space left on device" in reply
    assert uploader.files() == {"S01E01.ass"}
    subtitle = uploader.library / "S01E01.ass"
    assert subtitle.read_text(encoding="utf-8") == ASS

    # 失败后仍然可以重试
    assert "其中替换 1 个" in await uploader.send(make_zip(("S01E01.ass", SRT)))


async def test_files_for_the_same_target_are_written_once(uploader: Uploader):
    archive = make_zip(("a/S01E01.ass", ASS), ("b/S01E01.ass", SRT))
    for _ in range(2):
        reply = await uploader.send(archive)
        assert "压缩包内有多个文件对应 S01E01.ass，只写入第一个" in reply
        assert (uploader.library / "S01E01.ass").read_text(encoding="utf-8") == ASS


async def test_upload_succeeds_when_the_record_cannot_be_saved(
    uploader: Uploader, monkeypatch: pytest.MonkeyPatch
):
    async def fail(*_: Any) -> None:
        raise OperationalError("INSERT", {}, Exception("locked"))

    monkeypatch.setattr(SubtitleUploadRepository, "save", fail)
    archive = make_zip(("S01E01.ass", ASS))
    assert "字幕处理成功" in await uploader.send(archive)
    assert "没有您的上传记录" in await uploader.send(archive)


async def test_upload_records_accept_very_long_paths(uploader: Uploader):
    """PostgreSQL 的索引有长度上限，长路径不能直接作为键。"""
    path = "/媒体库" + "/很长的目录名" * 600
    async with async_session() as session:
        repo = SubtitleUploadRepository(session)
        await repo.save(USER, {path: "a" * 64, "/b": "b" * 64})
        await repo.save(USER, {path: "c" * 64})
        assert await repo.get_by_user(USER) == {path: "c" * 64, "/b": "b" * 64}
        assert await repo.get_by_user(OTHER) == {}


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
        assert "字幕处理成功" in await uploader.send(archive, user_id=ADMIN)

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
    # 没有写入的文件不占用大小额度
    (uploader.library / "S01E01.x.ass").write_text("original", encoding="utf-8")
    assert "已存在文件" in await uploader.send(subtitle("S01E01.x.ass", 0.4))
    assert "字幕处理成功" in await uploader.send(subtitle("S01E01.c.ass", 0.4))
    assert uploader.files() == {"S01E01.a.ass", "S01E01.c.ass", "S01E01.x.ass"}
    # 替换也会占用
    assert "超过今天剩余的" in await uploader.send(subtitle("S01E01.a.ass", 0.4))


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
    assert (await uploader.save_settings(user_id=USER)).status_code == 403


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


async def test_only_allowed_formats_are_written(uploader: Uploader):
    assert (await uploader.allow("srt", "ass")).status_code == 200
    system = await uploader.http.get("/api/settings/system", headers=login(ADMIN))
    assert system.json()["subtitle_formats"] == ["ass", "srt"]

    vtt = "WEBVTT\n\n00:01.000 --> 00:02.000\nhi"
    archive = make_zip(
        ("S01E01.a.ass", ASS),
        ("S01E01.b.SRT", SRT),
        ("S01E01.c.ass", SRT),  # 扩展名写错但两种格式都允许
        ("S01E01.d.vtt", vtt),
        ("S01E01.e.srt", vtt),  # 改扩展名绕不过去
        ("S01E01.f.sup", pgs()),
    )
    reply = await uploader.send(archive, user_id=ADMIN)
    assert uploader.files() == {"S01E01.a.ass", "S01E01.b.SRT", "S01E01.c.ass"}
    assert "S01E01.d.vtt: 不支持的字幕格式，可以上传 .ass、.ssa、.srt" in reply
    assert "S01E01.e.srt: 内容实际是 VTT 字幕，可以上传 .ass、.ssa、.srt" in reply
    assert "S01E01.f.sup: 不支持的字幕格式" in reply


async def test_upload_help_lists_the_allowed_formats(uploader: Uploader):
    archive = make_zip(("S01E01.ass", ASS))
    await uploader.send(archive)
    assert "`.ass` `.ssa` `.srt` `.vtt` `.sub` `.idx` `.sup`" in uploader.intro
    assert "`S1E2.字幕组.zh-Hans.ass`" in uploader.intro

    await uploader.allow("srt")
    assert "不支持的字幕格式，可以上传 .srt" in await uploader.send(archive)
    assert "**支持的后缀**: `.srt`\n" in uploader.intro
    # 示例也要换成允许的格式
    assert "`S1E2.字幕组.zh-Hans.srt`" in uploader.intro


@pytest.mark.parametrize("formats", [[], ["exe"], ["ass", "exe"], None])
async def test_invalid_format_settings_are_rejected(uploader: Uploader, formats: Any):
    response = await uploader.save_settings(subtitle_formats=formats)
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("name", "method", "app"),
    [
        ("tvdb-1.zip", "get_series_by_tvdb", "Sonarr"),
        ("tvdb-1.zip", "get_episode_by_series_id", "Sonarr"),
        ("tmdb-1.zip", "get_movie_by_tmdb", "Radarr"),
    ],
)
async def test_offline_library_is_explained(
    uploader: Uploader,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    method: str,
    app: str,
):
    """连不上时不能说成“找不到影片”，也不能把内网地址发给成员。"""

    async def refuse(*_: Any) -> None:
        raise httpx2.ConnectError("refused http://10.0.0.8:8989")

    monkeypatch.setattr(uploader, method, refuse)
    reply = await uploader.send(make_zip(("S01E01.ass", ASS)), name=name)
    assert f"暂时无法连接 {app}" in reply


async def test_unexpected_error_is_not_shown(
    uploader: Uploader, monkeypatch: pytest.MonkeyPatch
):
    async def fail(*_: Any, **__: Any) -> None:
        raise RuntimeError("http://10.0.0.8 /srv/media")

    monkeypatch.setattr(
        "services.subtitle_service.SubtitleService.handle_file_upload", fail
    )
    await uploader.send(make_zip(("S01E01.ass", ASS)))
    [(_, args, kwargs)] = [
        call for call in uploader.env.telegram.calls if call[0] == "send_message"
    ]
    notice = str((args, kwargs))
    assert "处理过程中发生错误" in notice
    assert "10.0.0.8" not in notice

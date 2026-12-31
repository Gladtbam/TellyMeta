"""NFO、翻译、MKV 与字幕处理：不确定时宁可不写，也不能写错或破坏原文件。"""

import json
import struct
import sys
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from xml.etree import ElementTree as ET

import httpx2
import pytest
from openai import AsyncOpenAI

from clients.ai_client import AIClientWarper
from clients.emby_client import EmbyClient
from core.task_utils import cancel_background_tasks, create_background_task
from models.sonarr import EpisodeResource, SeriesResource
from models.tmdb import TmdbFindPayload, TmdbSeason
from services.arr_events import resolve_mkv_task_target
from services.subtitle_service import MAX_ZIP_ENTRIES, SubtitleService
from services.subtitle_upload import build_intro
from workers import nfo_worker, translator_worker
from workers.mkv_utils import mkv_merge


def season(*episodes: tuple[int, str]) -> TmdbSeason:
    return TmdbSeason.model_validate(
        {
            "id": 1,
            "name": "S1",
            "overview": "",
            "season_number": 1,
            "episodes": [
                {
                    "id": 100 + number,
                    "name": f"标题{number}",
                    "overview": f"剧情{number}",
                    "air_date": air_date,
                    "episode_number": number,
                    "episode_type": "standard",
                    "season_number": 1,
                }
                for number, air_date in episodes
            ],
        }
    )


def test_same_day_episodes_need_matching_number():
    same_day = season((1, "2026-12-20"), (2, "2026-12-20"), (3, "2026-12-27"))
    second = same_day.find_aired_on("2026-12-20", 2)
    assert second is not None and second.episode_number == 2
    assert same_day.find_aired_on("2026-12-20", 14) is None
    # 当天只有一集时以日期为准：两个站点的集号可能不同（如连续编号）
    third = same_day.find_aired_on("2026-12-27", 27)
    assert third is not None and third.episode_number == 3
    assert same_day.find_aired_on("2026-12-28", 3) is None


class FakeTmdb:
    def __init__(self) -> None:
        self.missing: set[int] = set()

    async def find_info_by_external_id(self, *_args: Any) -> TmdbFindPayload:
        return TmdbFindPayload()

    async def get_tv_series_details(self, *_args: Any) -> None:
        return None

    async def get_tv_seasons_details(self, *_args: Any) -> TmdbSeason:
        numbers = [number for number in (1, 2, 3) if number not in self.missing]
        return season(*((number, "2026-12-20") for number in numbers))


def episode(number: int, path: Path) -> EpisodeResource:
    return EpisodeResource.model_validate(
        {
            "id": number,
            "seasonNumber": 1,
            "episodeNumber": number,
            "tvdbId": 9000 + number,
            "airDate": "2026-12-20",
            "hasFile": True,
            "episodeFile": {"id": 1, "path": str(path)},
        }
    )


async def test_nfo_for_same_day_and_multi_episode_files(tmp_path: Path):
    single, double = tmp_path / "S01E03.mkv", tmp_path / "S01E01-E02.mkv"
    sonarr = SimpleNamespace(
        server_name="Sonarr",
        get_episode_by_series_id=lambda _id: _done(
            [episode(1, double), episode(2, double), episode(3, single)]
        ),
    )
    series = SeriesResource.model_validate(
        {"id": 1, "title": "Show", "path": str(tmp_path), "tmdbId": 5}
    )
    assert await nfo_worker._rebuild_series_nfo(
        series,
        sonarr,  # type: ignore[arg-type]
        FakeTmdb(),  # type: ignore[arg-type]
        None,
        1,
    )

    def titles(path: Path) -> list[tuple[str | None, str | None]]:
        # 一个文件包含多集时，NFO 依次写出多个根元素
        body = path.with_suffix(".nfo").read_text().split("?>", 1)[1]
        root = ET.fromstring(f"<all>{body}</all>")
        return [(e.findtext("episode"), e.findtext("title")) for e in root]

    assert titles(single) == [("3", "标题3")]
    assert titles(double) == [("1", "标题1"), ("2", "标题2")]

    # 之后只查到其中一集时，不能用不完整的内容覆盖
    tmdb = FakeTmdb()
    tmdb.missing = {2}
    await nfo_worker._rebuild_series_nfo(series, sonarr, tmdb, None, 1)  # type: ignore[arg-type]
    assert titles(double) == [("1", "标题1"), ("2", "标题2")]


async def _done(value: Any) -> Any:
    return value


async def test_ignore_file_is_removed_after_interruption(tmp_path: Path):
    """停机或崩溃后 .ignore 不能遗留，否则媒体服务器会一直忽略该剧。"""
    ignore = tmp_path / ".ignore"
    entered = nfo_worker.asyncio.Event()

    async def work() -> None:
        async with nfo_worker._temporary_ignore_file(tmp_path):
            entered.set()
            await nfo_worker.asyncio.sleep(60)

    create_background_task(work())
    await entered.wait()
    left_behind = ignore.read_text()
    await cancel_background_tasks()
    assert not ignore.exists()

    ignore.write_text(left_behind)  # 上次进程被强制终止
    async with nfo_worker._temporary_ignore_file(tmp_path):
        assert ignore.exists()
    assert not ignore.exists()

    async with nfo_worker._temporary_ignore_file(tmp_path):
        async with nfo_worker._temporary_ignore_file(tmp_path):
            pass
        assert ignore.exists(), "同一目录的另一个任务仍在处理"
    assert not ignore.exists()
    assert not nfo_worker._ignored_folders

    ignore.write_text("*.tmp\n")  # 用户自己的文件
    async with nfo_worker._temporary_ignore_file(tmp_path):
        pass
    assert ignore.read_text() == "*.tmp\n"


class Translator:
    """一台 Emby、一个 AI 与登记重试用的调度器。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **item: Any) -> None:
        self.item: dict[str, Any] = {
            "Id": "7",
            "Type": "Series",
            "Name": "Show",
            "Overview": "Plot",
            "ServerId": "x",
            **item,
        }
        self.prompts: list[tuple[str, str]] = []
        self.failing: set[str] = set()
        self.retries: list[list[Any]] = []
        self.fields = ""
        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(self._emby), base_url="http://emby"
        )
        self.app = SimpleNamespace(
            state=SimpleNamespace(
                tmdb_client=None,
                media_clients={1: EmbyClient(client, "key", "Emby")},
                ai_client=self,
                scheduler=SimpleNamespace(
                    add_job=lambda *_a, **kw: self.retries.append(kw["args"])
                ),
            )
        )
        monkeypatch.setattr(translator_worker, "find_current_app", lambda: self.app)
        monkeypatch.setattr(
            translator_worker, "is_server_feature_enabled", lambda *_a: _done(True)
        )
        monkeypatch.setattr(
            translator_worker, "_emit_translator_error", lambda *_a, **_k: _done(None)
        )

    def _emby(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            self.item.update(json.loads(request.content))
            return httpx2.Response(204)
        self.fields = request.url.params["Fields"]
        return httpx2.Response(200, json={"Items": [self.item], "TotalRecordCount": 1})

    async def translate(self, field: str, text: str) -> str:
        self.prompts.append((field, text))
        if field in self.failing:
            raise RuntimeError("503")
        return f"译文{field}"

    async def run(self) -> None:
        """执行首次翻译，之后依次执行每次登记的重试。"""
        await translator_worker.translate_media_item(1, "7")
        for args in self.retries:
            await translator_worker.translate_media_item(*args)


async def test_ai_translation_runs_once_and_retries_end(
    monkeypatch: pytest.MonkeyPatch,
):
    translator = Translator(monkeypatch)
    await translator.run()
    assert translator.prompts == [("Name", "Show"), ("Overview", "Plot")]
    assert translator.item["Name"] == "译文Name（AI翻译）"
    assert len(translator.retries) == translator_worker._MAX_RETRIES
    # 回写会提交整个条目，读取时必须带上用户可能修改过的字段
    for name in ("Tags", "OriginalTitle", "CustomRating", "Settings"):
        assert name in translator.fields.split(", ")


async def test_ai_outage_keeps_finished_fields_and_retries(
    monkeypatch: pytest.MonkeyPatch,
):
    translator = Translator(monkeypatch)
    translator.failing = {"Overview"}
    await translator_worker.translate_media_item(1, "7")
    assert translator.item["Name"] == "译文Name（AI翻译）"
    assert translator.item["Overview"] == "Plot"
    translator.failing = set()
    await translator_worker.translate_media_item(*translator.retries[0])
    assert translator.item["Overview"] == "译文Overview（AI翻译）"


async def test_only_video_items_are_translated(monkeypatch: pytest.MonkeyPatch):
    translator = Translator(monkeypatch, Type="MusicAlbum", Name="Abbey Road")
    await translator.run()
    assert not translator.prompts and not translator.retries


@pytest.mark.parametrize(
    ("content", "finish_reason", "expected"),
    [
        ("你好", "stop", "你好"),
        ("<think>用户想要翻译</think>\n你好", "stop", "你好"),
        ("<think>用户想要翻译", "stop", None),
        ("你好，这是一段没有写完的", "length", None),
        ("Hello", "stop", None),
    ],
)
async def test_incomplete_ai_output_is_rejected(
    content: str, finish_reason: str, expected: str | None
):
    def reply(_request: httpx2.Request) -> httpx2.Response:
        choice = {
            "index": 0,
            "finish_reason": finish_reason,
            "message": {"role": "assistant", "content": content},
        }
        body = {"id": "1", "object": "chat.completion", "created": 1, "model": "m"}
        return httpx2.Response(200, json={**body, "choices": [choice]})

    ai = AIClientWarper("http://ai/v1", "key", "m")
    ai.client = AsyncOpenAI(
        api_key="key",
        base_url="http://ai/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(reply)),
    )
    assert await ai.translate("Name", "Hello") == expected


@pytest.fixture
def mkvmerge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """安装替身 mkvmerge；参数为输出文件的时长（秒），原文件固定为 7200 秒。"""
    folder = tmp_path / "bin"
    folder.mkdir()

    def install(output_seconds: int, video_duration: str = "") -> None:
        script = folder / "mkvmerge"
        script.write_text(
            f"""#!{sys.executable}
import json, sys
args = sys.argv[1:]
if args[0] == "-J":
    is_output = ".merging." in args[1]
    video = {{"tag_duration": "{video_duration}"}} if "{video_duration}" else {{}}
    tracks = [{{"id": 0, "type": "video", "properties": video}}, {{"id": 1, "type": "audio"}}]
    if not is_output:
        tracks.append({{"id": 2, "type": "subtitles", "properties": {{"language": "eng"}}}})
    seconds = {output_seconds} if is_output else 7200
    print(json.dumps({{"container": {{"properties": {{"duration": seconds * 10**9}}}}, "tracks": tracks}}))
else:
    open(args[1], "wb").write(b"new")
"""
        )
        script.chmod(0o755)

    monkeypatch.setenv("PATH", str(folder), prepend=":")
    return install


async def test_truncated_merge_does_not_replace_original(
    tmp_path: Path, mkvmerge: Callable[..., None]
):
    movie = tmp_path / "movie.mkv"
    movie.write_bytes(b"original")
    mkvmerge(60)
    succeeded, error = await mkv_merge(movie, stability_wait=0.01)
    assert not succeeded and error is not None and "时长不足" in error
    assert movie.read_bytes() == b"original"
    assert {path.name for path in tmp_path.iterdir()} == {"bin", "movie.mkv"}  # noqa: ASYNC240

    mkvmerge(7198)
    assert (await mkv_merge(movie, stability_wait=0.01))[0]
    assert movie.read_bytes() == b"new"

    # 待移除的字幕比视频长，移除后总时长变短是正常的
    movie.write_bytes(b"original")
    mkvmerge(7000, "01:56:40.500000000")
    assert (await mkv_merge(movie, stability_wait=0.01))[0]
    assert movie.read_bytes() == b"new"


def test_only_mkv_files_are_processed():
    client: Any = SimpleNamespace(path_mappings={}, map_remote_path=lambda _path: None)
    assert resolve_mkv_task_target("/tv/a.MKV", client)[0]
    for name in ("a.ts", "a.mp4", "a.iso"):
        assert resolve_mkv_task_target(f"/tv/{name}", client) == (False, None, None)


def test_subtitle_archive_names_and_entry_limit(tmp_path: Path):
    service = SubtitleService(cast(Any, None), {}, {})
    archive, target = tmp_path / "a.zip", tmp_path / "out"
    target.mkdir()
    with zipfile.ZipFile(archive, "w") as file:
        file.writestr("XXXX.S01E01.srt", "1")
        file.writestr("日本語.S01E02.srt", "2")
    # 中文 Windows 打包的文件名是 GBK 字节，且不声明编码
    archive.write_bytes(archive.read_bytes().replace(b"XXXX", "名字".encode("gbk")))
    assert service._extract_zip(str(archive), str(target)) is None
    names = {path.name: path.read_text() for path in target.iterdir()}
    assert names == {"名字.S01E01.srt": "1", "日本語.S01E02.srt": "2"}

    # WinRAR 等软件把正确的名称另存在 Unicode 附加字段中
    with zipfile.ZipFile(archive, "w") as file:
        for ascii_name, name in (("ab.ass", "简体.ass"), ("cd.ass", "繁体.ass")):
            info = zipfile.ZipInfo(ascii_name)
            data = struct.pack("<BL", 1, zlib.crc32(ascii_name.encode()))
            data += name.encode()
            info.extra = struct.pack("<HH", 0x7075, len(data)) + data
            file.writestr(info, name)
    assert service._extract_zip(str(archive), str(target)) is None
    for name in ("简体.ass", "繁体.ass"):
        assert (target / name).read_text() == name

    with zipfile.ZipFile(archive, "w") as file:
        for number in range(MAX_ZIP_ENTRIES + 1):
            file.writestr(f"{number}.srt", "")
    reason = service._extract_zip(str(archive), str(target))
    assert reason is not None and "文件过多" in reason


def test_subtitle_names_from_the_upload_help_keep_group_and_language(tmp_path: Path):
    """按上传说明的示例命名时，写入媒体库后语言代码仍紧挨着后缀。"""
    example = "S1E2.字幕组.zh-Hans.ass"
    service = SubtitleService(cast(Any, None), {}, {})
    intro = build_intro(service.allowed_extensions)
    assert f"`{example}`" in intro
    assert "字幕组或来源.字幕语言.后缀" in intro

    episode, movie = tmp_path / example, tmp_path / "流浪地球2.字幕组.zh-Hant.srt"
    episode.write_text(
        "[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,,你好", encoding="utf-8"
    )
    movie.write_text("1\n00:00:01,000 --> 00:00:02,000\n你好", encoding="utf-8")
    library = tmp_path / "library"
    library.mkdir()

    video = str(library / "Show - S01E02.mkv")
    assert service._process_series_file(episode, {"S1E2": video}) is None
    assert service._process_movie_file(movie, library, "Movie (2023)") is None
    assert {path.name for path in library.iterdir()} == {
        "Show - S01E02.字幕组.zh-Hans.ass",
        "Movie (2023).字幕组.zh-Hant.srt",
    }

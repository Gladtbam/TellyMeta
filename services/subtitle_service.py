import asyncio
import contextlib
import lzma
import re
import zipfile
import zlib
from collections.abc import Callable
from compression import zstd
from pathlib import Path, PurePosixPath

import aiofiles.tempfile
from httpx2 import HTTPError
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from core.config import get_settings
from core.telegram_message import TelegramMessage
from models.radarr import MovieResource
from models.sonarr import SeriesResource
from repositories.binding_repo import BindingRepository
from repositories.config_repo import ConfigRepository
from repositories.server_repo import ServerRepository
from repositories.subtitle_repo import SubtitleUploadRepository
from services.result import Result
from services.subtitle_content import SUBTITLE_EXTENSIONS, detect_subtitle_format
from services.subtitle_quota import UploadAllowance
from services.subtitle_writer import SubtitleWriter

settings = get_settings()

MAX_SINGLE_FILE_SIZE = 20 * 1024 * 1024
MAX_TOTAL_EXTRACT_SIZE = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 500
# 结果消息中列出的失败原因数量，避免超过 Telegram 的消息长度上限
MAX_LISTED_ERRORS = 5


def _decode_zip_name(entry: zipfile.ZipInfo) -> str:
    """还原压缩包内的文件名：未声明编码的条目通常来自中文 Windows（GBK）或 macOS（UTF-8）。"""
    # 两者不同表示条目另外附带了 Unicode 文件名，标准库已经采用
    if entry.flag_bits & 0x800 or entry.filename != entry.orig_filename:
        return entry.filename
    raw = entry.orig_filename.encode("cp437")
    for encoding in ("utf-8", "gbk"):
        with contextlib.suppress(UnicodeDecodeError):
            return raw.decode(encoding)
    return entry.filename


class SubtitleService:
    # 允许 Telegram 重复发送/转存时自动附加的序号后缀，如 tvdb-123 (1).zip、tmdb-456(2).zip
    ZIP_NAME_PATTERN = re.compile(
        r"^(tvdb|tmdb)-(\d+)(?:\s*\(\d+\))*\.zip$",
        re.IGNORECASE,
    )

    def __init__(
        self,
        session: AsyncSession,
        radarr_clients: dict[int, RadarrClient],
        sonarr_clients: dict[int, SonarrClient],
        allowance: UploadAllowance | None = None,
    ):
        self.config_repo = ConfigRepository(session)
        self.binding_repo = BindingRepository(session)
        self.server_repo = ServerRepository(session)
        self.upload_repo = SubtitleUploadRepository(session)
        self.radarr_clients: dict[int, RadarrClient] = radarr_clients
        self.sonarr_clients: dict[int, SonarrClient] = sonarr_clients
        self.allowance = allowance
        self.writer = SubtitleWriter()
        self.formats = frozenset(
            ConfigRepository.get_subtitle_config()["subtitle_formats"]
        )

    @staticmethod
    def parse_subtitle_zip_filename(file_name: str) -> tuple[str, int] | None:
        """解析字幕压缩包文件名中的媒体类型与外部 ID，兼容 Telegram 自动重命名后缀"""
        match = SubtitleService.ZIP_NAME_PATTERN.search((file_name or "").strip())
        if not match:
            return None
        return match.group(1).lower(), int(match.group(2))

    async def _get_bound_arr_ids(self, media_server_id: int) -> list[int]:
        """获取指定媒体服务器已绑定的去重 Arr 实例 ID 列表"""
        bindings = await self.binding_repo.get_by_media_id(media_server_id)
        return list(dict.fromkeys(b.arr_id for b in bindings))

    async def _format_arr_labels(self, arr_ids: list[int]) -> list[tuple[int, str]]:
        """获取 Arr 实例 ID 与可读名称列表，用于多实例匹配时提示明确目标"""
        labels: list[tuple[int, str]] = []
        for arr_id in arr_ids:
            server = await self.server_repo.get_by_id(arr_id)
            name = server.name if server else f"Arr#{arr_id}"
            labels.append((arr_id, name))
        return labels

    async def _find_media(
        self, media_type: str, media_id: int, arr_ids: list[int]
    ) -> list[tuple[int, SeriesResource | MovieResource]]:
        """返回收录了该影片的实例。

        Raises:
            HTTPError: 没有找到，且有实例无法连接，因此不能断定影片不存在。
        """
        matches: list[tuple[int, SeriesResource | MovieResource]] = []
        failure: HTTPError | None = None
        for arr_id in arr_ids:
            media: SeriesResource | MovieResource | None = None
            try:
                if media_type == "tvdb" and (sonarr := self.sonarr_clients.get(arr_id)):
                    media = await sonarr.get_series_by_tvdb(media_id)
                if media_type == "tmdb" and (radarr := self.radarr_clients.get(arr_id)):
                    media = await radarr.get_movie_by_tmdb(media_id)
            except HTTPError as exc:
                failure = exc
                logger.warning("查询 Arr 实例 {} 失败: {}", arr_id, exc)
            except ValueError as exc:
                logger.warning("Arr 实例 {} 返回的内容无法识别: {}", arr_id, exc)
            if media and media.id:
                matches.append((arr_id, media))
        if failure and not matches:
            raise failure
        return matches

    async def find_matching_arr_targets(
        self, media_server_id: int, media_type: str, media_id: int
    ) -> list[tuple[int, str]]:
        """在媒体服务器已绑定的 Arr 实例中查找匹配外部媒体 ID 的实例列表"""
        arr_ids = await self._get_bound_arr_ids(media_server_id)
        try:
            matches = await self._find_media(media_type, media_id, arr_ids)
        except HTTPError:
            # 处理文件时会再次查询并说明原因
            return []
        return await self._format_arr_labels([arr_id for arr_id, _ in matches])

    async def handle_file_upload(
        self,
        user_id: int,
        file_path: str,
        file_name: str,
        media_server_id: int | None = None,
        target_arr_id: int | None = None,
    ) -> Result:
        """处理字幕文件上传（限定在所属媒体服务器已绑定的 Arr 实例中定位目标）"""
        if media_server_id is None:
            return Result(False, "未指定所属媒体服务器，无法定位已绑定的 Arr 实例。")

        # 文件此时已经下载，命名错误等未写入的上传也计入次数
        if self.allowance and (reason := self.allowance.begin()):
            return Result(False, reason)

        # 检查文件名格式（兼容 Telegram 重传时附加的 (1) 等副本后缀）
        parsed = self.parse_subtitle_zip_filename(file_name)
        if not parsed:
            return Result(
                False,
                "文件名格式错误。请使用 `tvdb-ID.zip` 或 `tmdb-ID.zip` 命名 (例如 `tvdb-842675.zip`)。",
            )

        media_type, media_id = parsed

        bound_arr_ids = await self._get_bound_arr_ids(media_server_id)
        if not bound_arr_ids:
            return Result(
                False, "该媒体服务器未绑定任何 Sonarr/Radarr 实例，无法上传字幕。"
            )

        logger.info(
            "处理字幕上传: 用户={}, 媒体服={}, 类型={}, ID={}, 指定Arr={}",
            user_id,
            media_server_id,
            media_type,
            media_id,
            target_arr_id,
        )

        try:
            self.writer = SubtitleWriter(
                await self.upload_repo.get_by_user(user_id),
                can_replace_any=self.allowance is not None and self.allowance.is_admin,
            )
            result = await self._write_subtitles(
                media_type, media_id, file_path, bound_arr_ids, target_arr_id
            )
            await self._remember_uploads(user_id)
            return result
        except HTTPError as e:
            # 异常内容带有内网地址，只写入日志
            logger.warning("上传字幕时无法连接 Arr: {}", e)
            app = "Sonarr" if media_type == "tvdb" else "Radarr"
            return Result(False, f"暂时无法连接 {app}，请稍后再试。")
        except (OSError, ValueError, TypeError) as e:
            logger.exception(t"处理字幕时发生系统错误: {e}")
            return Result(False, "处理过程中发生系统错误，请联系管理员查看日志。")

    async def _remember_uploads(self, user_id: int) -> None:
        """记录本次写入的字幕，之后用户可以替换。"""
        if not self.writer.written:
            return
        try:
            await self.upload_repo.save(user_id, self.writer.written)
        except SQLAlchemyError as e:
            # 字幕已经写入，不能因此提示上传失败；只是之后无法自行替换
            logger.error("保存字幕上传记录失败: {}", e)

    async def _write_subtitles(
        self,
        media_type: str,
        media_id: int,
        zip_path: str,
        bound_arr_ids: list[int],
        target_arr_id: int | None,
    ) -> Result:
        """在已绑定的实例中找到影片，再将压缩包中的字幕写到视频旁边。"""
        if media_type == "tvdb":
            app, id_name, noun, connected = (
                "Sonarr",
                "TVDB",
                "剧集",
                self.sonarr_clients,
            )
        else:
            app, id_name, noun, connected = (
                "Radarr",
                "TMDB",
                "电影",
                self.radarr_clients,
            )

        arr_ids = [arr_id for arr_id in bound_arr_ids if arr_id in connected]
        if not arr_ids:
            return Result(
                False, f"该媒体服务器未绑定可用的 {app} 实例，无法上传{noun}字幕。"
            )
        if target_arr_id is not None:
            if target_arr_id not in arr_ids:
                return Result(False, f"指定的 {app} 实例未绑定到该媒体服务器或未连接。")
            arr_ids = [target_arr_id]

        matches = await self._find_media(media_type, media_id, arr_ids)
        if not matches:
            return Result(
                False,
                f"未在该媒体服务器已绑定的 {app} 实例中找到 {id_name} ID 为 {media_id} 的{noun}。",
            )
        if len(matches) > 1:
            labels = await self._format_arr_labels([arr_id for arr_id, _ in matches])
            desc = "、".join(f"{name}(ID:{aid})" for aid, name in labels)
            return Result(
                False,
                f"多个已绑定的 {app} 实例均匹配 {id_name} ID {media_id}（{desc}），请先明确目标实例后再处理。",
            )

        [(arr_id, media)] = matches
        if isinstance(media, SeriesResource):
            return await self._handle_series(
                self.sonarr_clients[arr_id], media, zip_path
            )
        return await self._handle_movie(media, zip_path)

    async def _handle_series(
        self, client: SonarrClient, series: SeriesResource, zip_path: str
    ) -> Result:
        """处理剧集字幕，按 SxxExx 对应到各集的视频文件"""
        assert series.id is not None
        episodes = await client.get_episode_by_series_id(series.id)
        if not episodes:
            return Result(False, "未找到该剧集的集数信息。")

        # 建立映射: S{season}E{episode} -> EpisodeFile Path
        episode_map = {}
        for ep in episodes:
            if ep.hasFile and ep.episodeFile and ep.episodeFile.path:
                key = f"S{ep.seasonNumber}E{ep.episodeNumber}"
                episode_map[key] = ep.episodeFile.path

        return await self._extract_and_process(
            zip_path, series.title, lambda f: self._process_series_file(f, episode_map)
        )

    def _process_series_file(
        self, sub_file_path: Path, episode_map: dict[str, str]
    ) -> str | None:
        """剧集单文件处理逻辑：返回错误信息或 None(成功)"""
        sub_filename = sub_file_path.name

        # 匹配 SxxExx
        ep_match = re.search(r"[sS](\d+)[eE](\d+)", sub_filename)
        if not ep_match:
            return f"忽略 {sub_filename}：文件名未包含 SxxExx 格式"

        season_num = int(ep_match.group(1))
        episode_num = int(ep_match.group(2))
        key = f"S{season_num}E{episode_num}"

        if key not in episode_map:
            return f"已跳过 {sub_filename}：媒体库中未找到 {key} 对应的视频文件"

        media_path = Path(episode_map[key])
        media_dir = media_path.parent
        # 获取媒体文件的基础名称 (无后缀)，例如 "Show.S01E01"
        media_basename = media_path.stem

        # 截取 SxxExx 之后的部分，例如 ".zh.comment.ass" 或 " - Title.zh.ass"
        remainder = sub_filename[ep_match.end() :]
        suffix_match = re.search(r"(?:\.[^.]+)+$", remainder)
        if suffix_match:
            suffixes = suffix_match.group()
        else:
            # 兜底：如果没提取到后缀，直接取原文件后缀
            suffixes = "".join(sub_file_path.suffixes)

        if reason := self._format_refusal(sub_file_path, suffixes):
            return f"跳过 {sub_filename}: {reason}"

        new_sub_path = media_dir / f"{media_basename}{suffixes}"

        return self.writer.write(sub_file_path, new_sub_path)

    async def _handle_movie(self, movie: MovieResource, zip_path: str) -> Result:
        """处理电影字幕"""
        if not movie.hasFile or not movie.movieFile or not movie.movieFile.path:
            return Result(False, "该电影在库中尚无视频文件，无法上传字幕。")

        movie_path = Path(movie.movieFile.path)
        media_dir = movie_path.parent
        media_basename = movie_path.stem

        return await self._extract_and_process(
            zip_path,
            movie.title,
            lambda f: self._process_movie_file(f, media_dir, media_basename),
        )

    def _process_movie_file(
        self, sub_file_path: Path, media_dir: Path, media_basename: str
    ) -> str | None:
        """电影单文件处理逻辑"""
        sub_filename = sub_file_path.name
        # 获取所有后缀 (如 .chi.srt)
        suffixes = "".join(sub_file_path.suffixes) or ".srt"

        if reason := self._format_refusal(sub_file_path, suffixes):
            return f"跳过 {sub_filename}: {reason}"

        new_sub_path = media_dir / f"{media_basename}{suffixes}"

        return self.writer.write(sub_file_path, new_sub_path)

    @property
    def allowed_extensions(self) -> list[str]:
        """当前允许上传的字幕扩展名。"""
        return [
            ext for ext, name in SUBTITLE_EXTENSIONS.items() if name in self.formats
        ]

    def _format_refusal(self, path: Path, suffixes: str) -> str | None:
        """扩展名与实际内容都必须是允许的格式，否则返回原因。"""
        # 不能用 Path.suffix：没有语言代码时只剩 ".ass"，会被当作没有扩展名的隐藏文件
        extension = f".{suffixes.rpartition('.')[2]}".lower()
        usable = f"可以上传 {'、'.join(self.allowed_extensions)}"
        if extension not in self.allowed_extensions:
            return f"不支持的字幕格式，{usable}"

        content = detect_subtitle_format(path)
        if content is None:
            return "内容不是有效的字幕"
        if content not in self.formats:
            return f"内容实际是 {content.upper()} 字幕，{usable}"
        return None

    def _extract_zip(self, zip_path: str, target_dir: str) -> str | None:
        """校验并解压字幕压缩包，返回拒绝原因；成功时返回 ``None``。"""
        try:
            with zipfile.ZipFile(zip_path, "r") as zip_ref:
                entries = zip_ref.infolist()
                if len(entries) > MAX_ZIP_ENTRIES:
                    return f"压缩包内文件过多 (超过 {MAX_ZIP_ENTRIES} 个)"
                for zinfo in entries:
                    zinfo.filename = _decode_zip_name(zinfo)
                    entry_path = PurePosixPath(zinfo.filename.replace("\\", "/"))
                    if entry_path.is_absolute() or ".." in entry_path.parts:
                        return f"发现不安全的文件路径: {zinfo.filename}"
                    if zinfo.flag_bits & 0x1:
                        return "不支持加密的压缩包，请移除密码后重新上传。"
                    if zinfo.file_size > MAX_SINGLE_FILE_SIZE:
                        return f"文件 {zinfo.filename} 过大 (超过 {MAX_SINGLE_FILE_SIZE // 1024 // 1024}MB)"

                total_size = sum(zinfo.file_size for zinfo in entries)
                if total_size > MAX_TOTAL_EXTRACT_SIZE:
                    return f"压缩包解压后总大小过大 (超过 {MAX_TOTAL_EXTRACT_SIZE // 1024 // 1024}MB)"
                if self.allowance and (
                    reason := self.allowance.size_refusal(total_size)
                ):
                    return reason

                zip_ref.extractall(target_dir, members=entries)
        except (
            zipfile.BadZipFile,
            zlib.error,
            lzma.LZMAError,
            zstd.ZstdError,
            EOFError,
        ):
            return "压缩包已损坏或不是有效的 Zip 文件，请重新打包后上传。"
        except NotImplementedError:
            return "压缩包使用了不支持的压缩算法，请以标准 Zip 格式重新打包。"
        return None

    @staticmethod
    def _process_files(
        source_dir: str, process_func: Callable[[Path], str | None]
    ) -> tuple[int, int, list[str]]:
        """逐个处理已解压的文件，返回 ``(成功数量, 写入字节数, 失败或跳过原因)``。"""
        files_processed = 0
        written_bytes = 0
        errors: list[str] = []
        for full_path in sorted(p for p in Path(source_dir).rglob("*") if p.is_file()):
            if "__MACOSX" in full_path.parts or full_path.name.startswith("."):
                continue
            try:
                error = process_func(full_path)
            except (OSError, ValueError) as e:
                logger.error("处理字幕文件 {} 时出错: {}", full_path.name, e)
                error = f"处理文件 {full_path.name} 时出错"
            if error:
                errors.append(error)
            else:
                files_processed += 1
                written_bytes += full_path.stat().st_size
        return files_processed, written_bytes, errors

    @staticmethod
    def _format_errors(errors: list[str]) -> str:
        """列出前几条失败原因，其余只写数量。"""
        lines = [f"• {error}" for error in errors[:MAX_LISTED_ERRORS]]
        if len(errors) > MAX_LISTED_ERRORS:
            lines.append(f"• ...等共 {len(errors)} 个失败/跳过原因")
        return "\n".join(lines)

    async def _extract_and_process(
        self,
        zip_path: str,
        media_title: str | None,
        process_func: Callable[[Path], str | None],
    ) -> Result:
        """通用解压和遍历逻辑"""
        async with aiofiles.tempfile.TemporaryDirectory() as temp_dir:
            # 解压与写入媒体库均为阻塞操作，放入线程池执行
            reject_reason = await asyncio.to_thread(
                self._extract_zip, zip_path, temp_dir
            )
            if reject_reason:
                return Result(False, reject_reason)

            files_processed, written_bytes, errors = await asyncio.to_thread(
                self._process_files, temp_dir, process_func
            )
            if self.allowance:
                self.allowance.add_written(written_bytes)

            if files_processed == 0:
                if not errors:
                    return Result(False, "压缩包内未找到有效文件。")
                reasons = self._format_errors(errors)
                return Result(
                    False,
                    TelegramMessage.render_markdown(t"""\
                        ❌ **字幕写入失败**（写入 0 个，失败/跳过 {len(errors)} 个）
                        🎬 媒体: {media_title}

                        **原因明细**:
                        {reasons}"""),
                )

            replaced = self.writer.describe_replaced()
            if errors:
                reasons = self._format_errors(errors)
                msg = TelegramMessage.render_markdown(t"""\
                    ⚠️ **字幕部分成功**
                    🎬 媒体: {media_title}
                    📥 成功写入: {files_processed} 个{replaced} | ❌ 失败/跳过: {len(errors)} 个

                    **主要原因**:
                    {reasons}""")
                return Result(True, msg)

            msg = TelegramMessage.render_markdown(t"""\
                ✅ **字幕处理成功**
                🎬 媒体: {media_title}
                📥 成功写入: {files_processed} 个文件{replaced}""")
            return Result(True, msg)

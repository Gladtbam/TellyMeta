import asyncio
import contextlib
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

import aiofiles
import aiofiles.os as aio_os
from loguru import logger

from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from clients.tmdb_client import TmdbClient
from clients.tvdb_client import TvdbClient
from models.radarr import MovieResource
from models.radarr_webhook import (
    RadarrWebhookAddedPayload,
)
from models.sonarr import EpisodeResource, SeriesResource
from models.sonarr_webhook import (
    SonarrEpisode,
    SonarrSeries,
    SonarrWebhookDownloadPayload,
    SonarrWebhookSeriesAddPayload,
)
from models.tmdb import TmdbEpisode
from models.tvdb import TvdbData, TvdbEpisodesData, TvdbPayload
from services.notification_renderer import NfoProcessFailedPayload
from services.notification_service import NotificationService, resolve_active_app


async def _emit_nfo_failure(
    *,
    target_path: str,
    nfo_kind: str,
    error: Exception | str,
    server_name: str = "",
    server_id: int | None = None,
) -> None:
    """记录 NFO 生成异常，并在主应用已初始化时通过统一通知管线发射告警。"""
    error_message = str(error) or type(error).__name__
    logger.error("处理 {} NFO 失败: {} - {}", nfo_kind, target_path, error_message)
    app = resolve_active_app()
    if app is None:
        return
    try:
        source_scope = f"{server_id}:" if server_id is not None else ""
        await NotificationService(app).emit(
            NfoProcessFailedPayload(
                target_path=target_path,
                nfo_kind=nfo_kind,
                error_message=error_message,
                server_name=server_name,
            ),
            server_id=server_id,
            source_key=f"nfo:{source_scope}{target_path}",
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("发射 NFO 告警通知失败: {}", exc)


VIDEO_EXTENSIONS = {
    ".mp4",
    ".mkv",
    ".avi",
    ".mov",
    ".wmv",
    ".flv",
    ".m4v",
    ".webm",
    ".ts",
}


@contextlib.asynccontextmanager
async def _temporary_ignore_file(path: Path):
    """创建临时 .ignore 文件上下文管理器；目录不存在时不做任何事"""
    ignore_file = path / ".ignore"
    created = False
    if await aio_os.path.isdir(path) and not await aio_os.path.exists(ignore_file):
        try:
            async with aiofiles.open(ignore_file, "w", encoding="utf-8") as f:
                await f.write("# Ignore file created by TellyMeta.\n")
            created = True
            logger.debug("已创建忽略文件: {}", ignore_file)
        except OSError as e:
            logger.error("创建忽略文件失败: {} - {}", ignore_file, e)

    try:
        yield
    finally:
        if created:
            try:
                await aio_os.remove(ignore_file)
                logger.debug("已删除忽略文件: {}", ignore_file)
            except OSError as e:
                logger.error("删除忽略文件失败: {} - {}", ignore_file, e)


def _validate_nfo_target_path(file_path: Path) -> Path:
    """校验 NFO 输出路径必须是独立的 .nfo 文件，严禁将视频或其它媒体文件作为写入目标"""
    if file_path.suffix.lower() != ".nfo":
        raise ValueError(f"非法的 NFO 输出路径（后缀必须为 .nfo）: {file_path}")
    if file_path.exists() and file_path.is_dir():
        raise ValueError(f"非法的 NFO 输出路径（目标为目录）: {file_path}")
    return file_path


# XML 1.0 禁止出现的控制字符（保留 \t、\n、\r）
_XML_INVALID_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# NFO 元素声明表：(字段类型, 上下文字段名, XML 标签名或 uniqueid type)
_NFO_SPECS: dict[str, tuple[str, tuple[tuple[str, str, str], ...]]] = {
    "movie": (
        "movie",
        (
            ("text", "title", "title"),
            ("text", "original_title", "originaltitle"),
            ("text", "rating", "rating"),
            ("text", "year", "year"),
            ("text", "plot", "plot"),
            ("list", "genres", "genre"),
            ("list", "tags", "tag"),
            ("text", "premiered", "premiered"),
            ("text", "runtime", "runtime"),
            ("uniqueid", "tmdb_id", "tmdb"),
            ("uniqueid", "imdb_id", "imdb"),
        ),
    ),
    "episode": (
        "episodedetails",
        (
            ("text", "title", "title"),
            ("text", "original_title", "originaltitle"),
            ("text_zero", "season_number", "season"),
            ("text_zero", "episode_number", "episode"),
            ("text", "plot", "plot"),
            ("text", "aired_date", "aired"),
            ("uniqueid", "tvdb_id", "tvdb"),
            ("uniqueid", "tmdb_id", "tmdb"),
            ("uniqueid", "imdb_id", "imdb"),
        ),
    ),
    "tvshow": (
        "tvshow",
        (
            ("text", "title", "title"),
            ("text", "original_title", "originaltitle"),
            ("text", "sort_title", "sorttitle"),
            ("text", "rating", "rating"),
            ("text", "plot", "plot"),
            ("text", "mpaa", "mpaa"),
            ("text", "premiered", "premiered"),
            ("text", "studio", "studio"),
            ("list", "genres", "genre"),
            ("uniqueid", "tmdb_id", "tmdb"),
            ("uniqueid", "tvdb_id", "tvdb"),
            ("uniqueid", "imdb_id", "imdb"),
        ),
    ),
}


def _clean_xml_text(value: Any) -> str:
    """剔除 XML 1.0 非法控制字符，确保 ElementTree 输出始终可解析。"""
    return _XML_INVALID_CHARS_RE.sub("", str(value))


def _render_nfo_xml(template_name: str, context: dict[str, Any]) -> str | None:
    """使用标准库 ElementTree 构建并缩进格式化 NFO XML 文档。

    Args:
        template_name: NFO 类型或兼容的模板文件名（支持 ``movie`` / ``movie.nfo.j2`` 等）。
        context: 元数据上下文字典。

    Returns:
        带 UTF-8 声明与 4 空格缩进的 XML 字符串；未知模板类型返回 ``None``。
    """
    kind = template_name.removesuffix(".j2").removesuffix(".nfo").strip().lower()
    spec = _NFO_SPECS.get(kind)
    if spec is None:
        return None

    root_tag, fields = spec
    root = ET.Element(root_tag)

    for field_kind, ctx_key, tag_or_type in fields:
        value = context.get(ctx_key)
        if field_kind == "text":
            if value:
                el = ET.SubElement(root, tag_or_type)
                el.text = _clean_xml_text(value)
        elif field_kind == "text_zero":
            # 季号与集号允许为 0（如 S00E00 特别篇），不能按布尔假值过滤
            if value is not None and value != "":
                el = ET.SubElement(root, tag_or_type)
                el.text = _clean_xml_text(value)
        elif field_kind == "list":
            if value:
                for item in value:
                    if item:
                        el = ET.SubElement(root, tag_or_type)
                        el.text = _clean_xml_text(item)
        elif field_kind == "uniqueid" and value:
            el = ET.SubElement(root, "uniqueid", {"type": tag_or_type})
            el.text = _clean_xml_text(value)

    ET.indent(root, space="    ")
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        + ET.tostring(root, encoding="unicode")
        + "\n"
    )


async def _generate_and_save_nfo(
    template_name: str,
    context: dict[str, Any],
    file_path: Path,
    *,
    has_metadata: bool = True,
    server_name: str = "",
    server_id: int | None = None,
) -> bool:
    """通用 NFO 生成与安全保存逻辑：先校验目标路径为 .nfo，再通过同目录临时文件原子写入

    ``has_metadata`` 为 ``False`` 表示元数据源没有返回内容：此时仅在文件不存在时写入只含
    外部 ID 的 NFO，不会覆盖已有的完整 NFO。
    """
    kind = (
        template_name.removesuffix(".j2").removesuffix(".nfo").strip().lower() or "nfo"
    )
    try:
        _validate_nfo_target_path(file_path)
    except ValueError as e:
        await _emit_nfo_failure(
            target_path=str(file_path),
            nfo_kind=kind,
            error=e,
            server_name=server_name,
            server_id=server_id,
        )
        return False

    if not has_metadata and await aio_os.path.exists(file_path):
        logger.warning("未获取到元数据，保留现有 NFO: {}", file_path)
        return False

    nfo_content = _render_nfo_xml(template_name, context)
    if not nfo_content:
        await _emit_nfo_failure(
            target_path=str(file_path),
            nfo_kind=kind,
            error=f"未知或空的 NFO 模板类型: {template_name}",
            server_name=server_name,
            server_id=server_id,
        )
        return False

    tmp_path = file_path.with_name(f".{file_path.name}.{os.getpid()}.tmp")
    try:
        async with aiofiles.open(tmp_path, "w", encoding="utf-8") as nfo_file:
            await nfo_file.write(nfo_content)
        await aio_os.replace(tmp_path, file_path)
        logger.info("已创建 NFO 文件: {}", file_path)
        return True
    except OSError as e:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
        await _emit_nfo_failure(
            target_path=str(file_path),
            nfo_kind=kind,
            error=e,
            server_name=server_name,
            server_id=server_id,
        )
        return False


async def _tvdb_translation(
    request: Awaitable[TvdbPayload | None],
) -> TvdbData | None:
    """读取 TVDB 中文翻译；TVDB 只是补充来源，失败时降级为仅使用 TMDB。"""
    try:
        payload = await request
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("获取 TVDB 翻译失败，仅使用 TMDB 元数据: {}", exc)
        return None
    return payload.data if payload and isinstance(payload.data, TvdbData) else None


async def _get_episode_context(
    tmdb: TmdbClient,
    tvdb: TvdbClient | None,
    series_tmdb_id: int,
    ep_obj: EpisodeResource | SonarrEpisode,
) -> dict:
    """获取单集 NFO 上下文数据"""
    tvdb_id = ep_obj.tvdbId
    season_num = ep_obj.seasonNumber
    ep_num = ep_obj.episodeNumber
    air_date = str(ep_obj.airDate) if ep_obj.airDate else None

    # TVDB
    tvdb_data: TvdbData | None = None
    tvdb_ext_data: TvdbEpisodesData | None = None

    if tvdb and tvdb_id is not None:
        tvdb_data = await _tvdb_translation(tvdb.episodes_translations(tvdb_id))
        if not tvdb_data:
            with contextlib.suppress(Exception):
                tvdb_ext_data = await tvdb.episodes_extended(tvdb_id)

    # TMDB
    tmdb_ep: TmdbEpisode | None = None
    if tvdb_id is not None:
        tmdb_find = await tmdb.find_info_by_external_id("tvdb_id", str(tvdb_id))
        if tmdb_find and tmdb_find.tv_episode_results:
            tmdb_ep = tmdb_find.tv_episode_results[0]

    if not tmdb_ep and series_tmdb_id > 0 and season_num is not None:
        target_air_date = (tvdb_ext_data.aired if tvdb_ext_data else None) or air_date

        if target_air_date:
            tmdb_season = await tmdb.get_tv_seasons_details(series_tmdb_id, season_num)
            if not tmdb_season:
                series_info = await tmdb.get_tv_series_details(series_tmdb_id)
                if series_info and series_info.seasons:
                    tmdb_season = await tmdb.get_tv_seasons_details(
                        series_tmdb_id, series_info.seasons[-1].season_number
                    )

            if tmdb_season and tmdb_season.episodes:
                for ep in tmdb_season.episodes:
                    if ep.air_date == target_air_date:
                        tmdb_ep = ep
                        break

    tmdb_title = None
    if (
        tmdb_ep
        and tmdb_ep.name
        and not re.match(
            r"^(第[\d ]+集|Episode\s*[\d ]+)$", tmdb_ep.name, re.IGNORECASE
        )
    ):
        tmdb_title = tmdb_ep.name

    title = (tvdb_data.name if tvdb_data else None) or tmdb_title

    plot = (tvdb_data.overview if tvdb_data else None) or (
        tmdb_ep.overview if tmdb_ep else None
    )

    return {
        "title": title,
        "plot": plot,
        "season_number": season_num,
        "episode_number": ep_num,
        "aired_date": (tmdb_ep.air_date if tmdb_ep else None) or air_date,
        "tvdb_id": tvdb_id,
        "tmdb_id": tmdb_ep.id if tmdb_ep else None,
    }


async def create_series_nfo_from_resource(
    series: SeriesResource | SonarrSeries,
    tmdb: TmdbClient,
    tvdb: TvdbClient | None = None,
    is_override: bool = True,
    *,
    server_name: str = "",
    server_id: int | None = None,
) -> None:
    """从剧集资源对象创建 NFO"""
    if not series.path:
        return
    if not await aio_os.path.isdir(series.path):
        # Sonarr 默认在首次导入时才创建剧集目录
        logger.info("剧集目录尚不存在，跳过 NFO: {}", series.path)
        return

    nfo_path = Path(series.path) / "tvshow.nfo"
    if await aio_os.path.exists(nfo_path) and not is_override:
        logger.debug("NFO 文件已存在且未设置覆盖，跳过: {}", nfo_path)
        return

    try:
        tvdb_data = (
            await _tvdb_translation(tvdb.series_translations(series.tvdbId))
            if tvdb and series.tvdbId is not None
            else None
        )
        tmdb_payload = (
            await tmdb.get_tv_series_details(series.tmdbId)
            if series.tmdbId is not None
            else None
        )
    except Exception as e:  # pylint: disable=broad-exception-caught
        await _emit_nfo_failure(
            target_path=str(nfo_path),
            nfo_kind="tvshow",
            error=e,
            server_name=server_name,
            server_id=server_id,
        )
        return

    context = {
        "title": (tvdb_data.name if tvdb_data else None)
        or (tmdb_payload.name if tmdb_payload else None)
        or series.title,
        "original_title": getattr(tmdb_payload, "original_name", None),
        "plot": (tvdb_data.overview if tvdb_data else None)
        or (tmdb_payload.overview if tmdb_payload else None)
        or series.overview,
        "genres": (
            list(tmdb_payload.genres)
            if tmdb_payload and tmdb_payload.genres
            else getattr(series, "genres", [])
        ),
        "premiered": getattr(tmdb_payload, "first_air_date", None),
        "imdb_id": series.imdbId,
        "tvdb_id": series.tvdbId,
        "tmdb_id": series.tmdbId,
    }

    await _generate_and_save_nfo(
        "tvshow",
        context,
        nfo_path,
        has_metadata=bool(tvdb_data or tmdb_payload),
        server_name=server_name,
        server_id=server_id,
    )


async def create_episode_nfo_from_resource(
    series: SeriesResource | SonarrSeries,
    episode: EpisodeResource,
    tmdb: TmdbClient,
    tvdb: TvdbClient | None = None,
    is_override: bool = True,
    *,
    server_name: str = "",
    server_id: int | None = None,
) -> None:
    """从 API 资源对象创建单集 NFO"""
    if not episode.hasFile or not episode.episodeFile or not episode.episodeFile.path:
        return

    nfo_path = Path(episode.episodeFile.path).with_suffix(".nfo")
    if await aio_os.path.exists(nfo_path) and not is_override:
        logger.debug("NFO 文件已存在且未设置覆盖，跳过: {}", nfo_path)
        return

    try:
        context = await _get_episode_context(tmdb, tvdb, series.tmdbId or 0, episode)
    except Exception as e:  # pylint: disable=broad-exception-caught
        await _emit_nfo_failure(
            target_path=str(nfo_path),
            nfo_kind="episode",
            error=e,
            server_name=server_name,
            server_id=server_id,
        )
        return
    await _generate_and_save_nfo(
        "episode",
        context,
        nfo_path,
        has_metadata=bool(context["title"] or context["plot"]),
        server_name=server_name,
        server_id=server_id,
    )


async def _rebuild_series_nfo(
    series: SeriesResource,
    sonarr_client: SonarrClient,
    tmdb_client: TmdbClient,
    tvdb_client: TvdbClient | None,
    server_id: int | None,
) -> bool:
    """重建单部剧集及其全部已有单集文件的 NFO；已有文件但目录不可访问时返回 ``False``。"""
    assert series.id is not None
    await create_series_nfo_from_resource(
        series,
        tmdb_client,
        tvdb_client,
        server_name=sonarr_client.server_name,
        server_id=server_id,
    )
    episodes = [
        ep
        for ep in await sonarr_client.get_episode_by_series_id(series.id) or []
        if ep.hasFile and ep.episodeFile
    ]
    if episodes and series.path and not await aio_os.path.isdir(series.path):
        return False
    for ep in episodes:
        await create_episode_nfo_from_resource(
            series,
            ep,
            tmdb_client,
            tvdb_client,
            server_name=sonarr_client.server_name,
            server_id=server_id,
        )
        await asyncio.sleep(0.2)
    return True


async def _report_unreachable_folders(
    unreachable: list[str], *, nfo_kind: str, server_name: str, server_id: int | None
) -> None:
    """将重建期间已有文件但目录不可访问的媒体汇总为一条告警（通常为路径映射或挂载问题）。"""
    if not unreachable:
        return
    await _emit_nfo_failure(
        target_path=unreachable[0],
        nfo_kind=nfo_kind,
        error=f"{len(unreachable)} 个已有文件的媒体目录不可访问，请检查路径映射或挂载",
        server_name=server_name,
        server_id=server_id,
    )


async def rebuild_sonarr_metadata_task(
    sonarr_client: SonarrClient,
    tmdb_client: TmdbClient | None,
    tvdb_client: TvdbClient | None,
    *,
    server_id: int | None = None,
) -> None:
    """遍历 Sonarr 库并重建所有 NFO"""
    if not tmdb_client:
        logger.error("TMDB 客户端未配置，无法执行 Sonarr 元数据重建任务")
        return

    logger.info("开始重建 Sonarr ({}) 元数据...", sonarr_client.server_name)

    try:
        all_series = await sonarr_client.get_all_series()
        if not all_series:
            logger.warning("Sonarr 库为空或获取失败。")
            return

        total = len(all_series)
        logger.info("共获取到 {} 部剧集，开始处理...", total)

        unreachable: list[str] = []
        for index, series in enumerate(all_series, 1):
            if series.id is None:
                continue
            logger.info("[{}/{}] 处理剧集: {}", index, total, series.title)

            try:
                if not await _rebuild_series_nfo(
                    series, sonarr_client, tmdb_client, tvdb_client, server_id
                ):
                    unreachable.append(str(series.path))
            except Exception as e:  # pylint: disable=broad-exception-caught
                # 单部剧集失败不应中断其余剧集
                await _emit_nfo_failure(
                    target_path=series.path or str(series.title),
                    nfo_kind="episode",
                    error=e,
                    server_name=sonarr_client.server_name,
                    server_id=server_id,
                )

            await asyncio.sleep(1)

        await _report_unreachable_folders(
            unreachable,
            nfo_kind="tvshow",
            server_name=sonarr_client.server_name,
            server_id=server_id,
        )
        logger.info("Sonarr ({}) 元数据重建完成。", sonarr_client.server_name)

    except Exception as e:  # pylint: disable=broad-exception-caught
        await _emit_nfo_failure(
            target_path=f"sonarr:{sonarr_client.server_name}",
            nfo_kind="tvshow",
            error=e,
            server_name=sonarr_client.server_name,
            server_id=server_id,
        )


async def create_series_nfo(
    payload: SonarrWebhookSeriesAddPayload,
    tmdb: TmdbClient,
    tvdb: TvdbClient | None = None,
    *,
    server_name: str = "",
    server_id: int | None = None,
) -> None:
    """Webhook: 创建剧集 NFO"""
    await create_series_nfo_from_resource(
        payload.series,
        tmdb,
        tvdb,
        False,
        server_name=server_name,
        server_id=server_id,
    )


async def create_episode_nfo(
    payload: SonarrWebhookDownloadPayload,
    tmdb: TmdbClient,
    tvdb: TvdbClient | None = None,
    *,
    server_name: str = "",
    server_id: int | None = None,
) -> None:
    """Webhook: 创建单集 NFO"""
    if not payload.episodes or not payload.episodeFile:
        return

    episode = payload.episodes[0]
    nfo_path = Path(payload.episodeFile.path).with_suffix(".nfo")

    try:
        context = await _get_episode_context(tmdb, tvdb, payload.series.tmdbId, episode)
    except Exception as e:  # pylint: disable=broad-exception-caught
        await _emit_nfo_failure(
            target_path=str(nfo_path),
            nfo_kind="episode",
            error=e,
            server_name=server_name,
            server_id=server_id,
        )
        return
    await _generate_and_save_nfo(
        "episode",
        context,
        nfo_path,
        has_metadata=bool(context["title"] or context["plot"]),
        server_name=server_name,
        server_id=server_id,
    )


async def handle_series_add_metadata(
    client: SonarrClient,
    payload: SonarrWebhookSeriesAddPayload,
    tmdb: TmdbClient,
    tvdb: TvdbClient | None = None,
    *,
    server_id: int | None = None,
) -> None:
    """处理剧集添加事件"""
    async with _temporary_ignore_file(Path(payload.series.path)):
        await create_series_nfo(
            payload,
            tmdb,
            tvdb,
            server_name=client.server_name,
            server_id=server_id,
        )
        await asyncio.sleep(60)

        logger.info("正在为新添加的剧集 {} 检查现有集数...", payload.series.title)
        try:
            episodes = await client.get_episode_by_series_id(payload.series.id)
            if episodes:
                count = 0
                for ep in episodes:
                    if ep.hasFile and ep.episodeFile and ep.episodeFile.path:
                        await create_episode_nfo_from_resource(
                            payload.series,
                            ep,
                            tmdb,
                            tvdb,
                            False,
                            server_name=client.server_name,
                            server_id=server_id,
                        )
                        count += 1

                if count > 0:
                    logger.info(
                        "已补全剧集 {} 的 {} 个现有文件 NFO",
                        payload.series.title,
                        count,
                    )
        except Exception as e:  # pylint: disable=broad-exception-caught
            await _emit_nfo_failure(
                target_path=payload.series.path,
                nfo_kind="episode",
                error=e,
                server_name=client.server_name,
                server_id=server_id,
            )


async def create_movie_nfo(
    nfo_path: Path,
    tmdb_id: int,
    tmdb: TmdbClient | None,
    is_override: bool = True,
    *,
    server_name: str = "",
    server_id: int | None = None,
) -> None:
    """生成电影 NFO（仅允许写入独立 .nfo 文件）"""
    try:
        _validate_nfo_target_path(nfo_path)
    except ValueError as e:
        await _emit_nfo_failure(
            target_path=str(nfo_path),
            nfo_kind="movie",
            error=e,
            server_name=server_name,
            server_id=server_id,
        )
        return
    if not tmdb:
        logger.error("TMDB 客户端未配置，无法执行电影元数据重建任务")
        return
    if await aio_os.path.exists(nfo_path) and not is_override:
        logger.debug("NFO 文件已存在且未设置覆盖，跳过: {}", nfo_path)
        return

    try:
        movie_info = await tmdb.get_movie_details(tmdb_id)
    except Exception as e:  # pylint: disable=broad-exception-caught
        await _emit_nfo_failure(
            target_path=str(nfo_path),
            nfo_kind="movie",
            error=e,
            server_name=server_name,
            server_id=server_id,
        )
        return

    context = {
        "title": movie_info.title if movie_info else None,
        "original_title": movie_info.original_title if movie_info else None,
        "year": (
            movie_info.release_date.split("-")[0]
            if movie_info and movie_info.release_date
            else None
        ),
        "premiered": movie_info.release_date if movie_info else None,
        "runtime": movie_info.runtime if movie_info else None,
        "plot": movie_info.overview if movie_info else None,
        "genres": movie_info.genres if movie_info else None,
        "imdb_id": movie_info.imdb_id if movie_info else None,
        "tmdb_id": tmdb_id,
    }
    await _generate_and_save_nfo(
        "movie",
        context,
        nfo_path,
        has_metadata=movie_info is not None,
        server_name=server_name,
        server_id=server_id,
    )


def _iter_video_files(folder_path: Path) -> list[Path]:
    """同步扫描目录下的视频文件列表，供异步任务通过线程池调用。"""
    return [
        file
        for file in folder_path.iterdir()
        if file.is_file() and file.suffix.lower() in VIDEO_EXTENSIONS
    ]


async def handle_movie_add_metadata(
    payload: RadarrWebhookAddedPayload,
    tmdb: TmdbClient | None,
    *,
    server_name: str = "",
    server_id: int | None = None,
) -> None:
    """处理电影添加事件"""
    folder_path = Path(payload.movie.folderPath)
    if not await aio_os.path.isdir(folder_path):
        logger.info("电影目录尚不存在，跳过 NFO: {}", folder_path)
        return
    async with _temporary_ignore_file(folder_path):
        logger.info("正在为新添加的电影 {} 检查现有文件...", payload.movie.title)
        try:
            video_files = await asyncio.to_thread(_iter_video_files, folder_path)
            for file in video_files:
                await create_movie_nfo(
                    file.with_suffix(".nfo"),
                    payload.movie.tmdbId,
                    tmdb,
                    False,
                    server_name=server_name,
                    server_id=server_id,
                )
        except Exception as e:  # pylint: disable=broad-exception-caught
            await _emit_nfo_failure(
                target_path=str(folder_path),
                nfo_kind="movie",
                error=e,
                server_name=server_name,
                server_id=server_id,
            )


async def create_movie_nfo_from_resource(
    movie: MovieResource,
    tmdb: TmdbClient,
    *,
    server_name: str = "",
    server_id: int | None = None,
) -> None:
    """从资源创建电影 NFO"""
    if not movie.path or movie.tmdbId is None:
        return
    folder_path = Path(movie.path)
    if not await aio_os.path.isdir(folder_path):
        logger.info("电影目录尚不存在，跳过 NFO: {}", folder_path)
        return
    async with _temporary_ignore_file(folder_path):
        try:
            video_files = await asyncio.to_thread(_iter_video_files, folder_path)
            for file in video_files:
                await create_movie_nfo(
                    file.with_suffix(".nfo"),
                    movie.tmdbId,
                    tmdb,
                    server_name=server_name,
                    server_id=server_id,
                )
        except OSError as e:
            await _emit_nfo_failure(
                target_path=str(folder_path),
                nfo_kind="movie",
                error=e,
                server_name=server_name,
                server_id=server_id,
            )


async def rebuild_radarr_metadata_task(
    radarr_client: RadarrClient,
    tmdb_client: TmdbClient | None,
    *,
    server_id: int | None = None,
) -> None:
    """遍历 Radarr 库并重建所有 NFO"""
    if not tmdb_client:
        logger.error("TMDB 客户端未配置，无法执行 Radarr 元数据重建任务")
        return

    logger.info("开始重建 Radarr 元数据...")
    try:
        all_movies = await radarr_client.get_all_movies()
        if not all_movies:
            logger.info("Radarr 库为空或获取失败。")
            return

        total = len(all_movies)
        logger.info("共获取到 {} 部电影，开始处理...", total)

        unreachable: list[str] = []
        for index, movie in enumerate(all_movies, 1):
            if movie.id is None:
                continue
            if movie.hasFile and movie.path and not await aio_os.path.isdir(movie.path):
                unreachable.append(movie.path)
                continue
            logger.info("[{}/{}] 处理电影: {}", index, total, movie.title)
            await create_movie_nfo_from_resource(
                movie,
                tmdb_client,
                server_name=radarr_client.server_name,
                server_id=server_id,
            )

        await _report_unreachable_folders(
            unreachable,
            nfo_kind="movie",
            server_name=radarr_client.server_name,
            server_id=server_id,
        )
        logger.info("Radarr ({}) 元数据重建完成。", radarr_client.server_name)
    except Exception as e:  # pylint: disable=broad-exception-caught
        await _emit_nfo_failure(
            target_path=f"radarr:{radarr_client.server_name}",
            nfo_kind="movie",
            error=e,
            server_name=radarr_client.server_name,
            server_id=server_id,
        )

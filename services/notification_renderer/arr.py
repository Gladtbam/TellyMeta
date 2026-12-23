"""Sonarr / Radarr 下载、新增、抓取、重命名与删除卡片。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Literal

from core.telegram_message import TelegramMessage
from models.events import NotificationEvent
from models.nginx import format_traffic_bytes
from models.radarr_webhook import (
    CustomFormatInfoDto,
    MediaCover,
    RadarrWebhookAddedPayload,
    RadarrWebhookDownloadPayload,
    RadarrWebhookGrabPayload,
    RadarrWebhookMovieDeletePayload,
    RadarrWebhookMovieFileDeletePayload,
    RadarrWebhookRenamePayload,
)
from models.sonarr_webhook import (
    SonarrEpisode,
    SonarrWebhookDownloadPayload,
    SonarrWebhookEpisodeDeletePayload,
    SonarrWebhookGrabPayload,
    SonarrWebhookRenamePayload,
    SonarrWebhookSeriesAddPayload,
    SonarrWebhookSeriesDeletePayload,
)
from services.notification_renderer.account import _EPISODE_TITLE_MAX_CHARS
from services.notification_renderer.base import (
    RenderedNotification,
    _format_expandable_quote,
    _format_year_part,
    _join_card_sections,
    _make_rendered,
    _truncate_text,
)
from services.notification_renderer.media_common import (
    MediaTechSpec,
    _build_library_external_links,
    _format_media_spec_lines,
    _normalize_genres,
    extract_arr_media_spec,
    extract_arr_poster_url,
)


@dataclass(frozen=True, slots=True)
class EpisodeDetail:
    """标准化剧集单集描述结构。"""

    season_number: int
    episode_number: int
    title: str = ""
    air_date: str = ""


_ARR_DELETE_REASON_LABELS: dict[str, str] = {
    "upgrade": "洗版替换",
    "manual": "手动删除",
    "missingfromdisk": "磁盘文件缺失",
    "nolinkedepisodes": "无关联剧集",
    "manualoverride": "手动覆盖",
}


_ARR_ADD_METHOD_LABELS: dict[str, str] = {
    "manual": "手动添加",
    "list": "订阅列表",
    "collection": "合集自动添加",
}


_SONARR_RELEASE_TYPE_LABELS: dict[str, str] = {
    "singleepisode": "单集",
    "multiepisode": "多集合集",
    "seasonpack": "整季包",
    "multiseasonpack": "多季合集",
}


def _format_arr_delete_reason(reason: str) -> str:
    """将 Sonarr/Radarr 删除原因枚举格式化为中文说明并保留英文原值。"""
    cleaned = reason.strip()
    if not cleaned:
        return ""
    cn = _ARR_DELETE_REASON_LABELS.get(cleaned.lower())
    return f"{cn} ({cleaned})" if cn else cleaned


def _format_arr_add_method(method: str) -> str:
    """将 Radarr 添加方式枚举格式化为中文说明并保留英文原值。"""
    cleaned = method.strip()
    if not cleaned:
        return ""
    cn = _ARR_ADD_METHOD_LABELS.get(cleaned.lower())
    return f"{cn} ({cleaned})" if cn else cleaned


def _format_sonarr_release_type(release_type: str) -> str:
    """将 Sonarr 发布包类型映射为简洁中文徽章。"""
    cleaned = release_type.strip().lower()
    if not cleaned or cleaned == "unknown":
        return ""
    return _SONARR_RELEASE_TYPE_LABELS.get(cleaned, release_type.strip())


def _normalize_episodes(
    episodes: Sequence[SonarrEpisode | EpisodeDetail | Mapping[str, Any]],
) -> list[EpisodeDetail]:
    """将 Sonarr 模型、字典或标准结构统一归一化为 ``EpisodeDetail`` 列表。"""
    normalized: list[EpisodeDetail] = []
    for ep in episodes:
        if isinstance(ep, EpisodeDetail):
            normalized.append(ep)
        elif isinstance(ep, SonarrEpisode):
            normalized.append(
                EpisodeDetail(
                    season_number=ep.seasonNumber,
                    episode_number=ep.episodeNumber,
                    title=ep.title or "",
                    air_date=ep.airDate.isoformat() if ep.airDate else "",
                )
            )
        else:
            raw_air = ep.get("air_date") or ep.get("airDate") or ""
            normalized.append(
                EpisodeDetail(
                    season_number=int(
                        ep.get("season_number") or ep.get("seasonNumber") or 0
                    ),
                    episode_number=int(
                        ep.get("episode_number") or ep.get("episodeNumber") or 0
                    ),
                    title=str(ep.get("title") or ""),
                    air_date=str(raw_air) if raw_air else "",
                )
            )
    return normalized


def _extract_custom_format_fields(
    cf_info: CustomFormatInfoDto | None,
) -> tuple[int | None, tuple[str, ...]]:
    """从 Arr 自定义格式模型提取评分与格式名称元组。"""
    if cf_info is None:
        return None, ()
    names = tuple(
        cf.name.strip() for cf in cf_info.customFormats if cf.name and cf.name.strip()
    )
    return cf_info.customFormatScore, names


def _format_episodes_html(episodes: list[EpisodeDetail], *, max_items: int = 8) -> str:
    """按紧凑 Notifiarr 风格安全渲染剧集单集列表，超过 3 集自动折叠为可展开引用块。"""
    if not episodes:
        return ""
    if len(episodes) == 1:
        ep = episodes[0]
        code = f"S{ep.season_number:02d}E{ep.episode_number:02d}"
        air_part = f" ({ep.air_date})" if ep.air_date else ""
        if ep.title.strip():
            return TelegramMessage.render_html(
                t"🎬 <b>单集</b>: <code>{code}</code> · {ep.title}{air_part}"
            )
        return TelegramMessage.render_html(
            t"🎬 <b>单集</b>: <code>{code}</code>{air_part}"
        )

    lines: list[str] = []
    for ep in episodes[:max_items]:
        code = f"S{ep.season_number:02d}E{ep.episode_number:02d}"
        if title := _truncate_text(ep.title, _EPISODE_TITLE_MAX_CHARS):
            lines.append(
                TelegramMessage.render_html(t"• <code>{code}</code> · {title}")
            )
        else:
            lines.append(TelegramMessage.render_html(t"• <code>{code}</code>"))
    if len(episodes) > max_items:
        lines.append(
            TelegramMessage.render_html(
                t"… 其余 {len(episodes) - max_items} 集已省略（共 {len(episodes)} 集）"
            )
        )
    joined = "\n".join(lines)
    if len(episodes) > 3:
        header = TelegramMessage.render_html(
            t"🎬 <b>单集</b>: 共 <code>{len(episodes)}</code> 集"
        )
        return f"{header}\n<blockquote expandable>{joined}</blockquote>"
    return joined


def _render_custom_format_html(score: int | None, formats: Sequence[str]) -> str:
    """将 Arr 自定义格式评分与命中标签渲染为紧凑 Notifiarr 单行 HTML 片段。"""
    cleaned = [str(f).strip() for f in formats if str(f).strip()]
    has_score = score is not None and score != 0
    if not has_score and not cleaned:
        return ""
    parts: list[str] = []
    if has_score:
        assert score is not None
        sign = "+" if score > 0 else ""
        parts.append(TelegramMessage.render_html(t"<b>{sign}{score}</b>"))
    if cleaned:
        chips = " ".join(
            TelegramMessage.render_html(t"<code>{name}</code>") for name in cleaned[:6]
        )
        if len(cleaned) > 6:
            chips = f"{chips} <code>+{len(cleaned) - 6}</code>"
        parts.append(chips)
    return f"🎯 <b>格式</b>: {' · '.join(parts)}"


def _build_arr_links_line(
    item_type: str,
    *,
    tmdb_id: int | str | None = None,
    tvdb_id: int | str | None = None,
    imdb_id: str | None = None,
) -> str:
    """为 Sonarr/Radarr 卡片渲染紧凑的 TMDB / TVDB / IMDb 外链直达行。"""
    links = _build_library_external_links(
        item_type,
        tmdb_id=str(tmdb_id) if tmdb_id else None,
        tvdb_id=str(tvdb_id) if tvdb_id else None,
        imdb_id=imdb_id,
    )
    if not links:
        return ""
    return f"🔗 <b>链接</b>: {' · '.join(links)}"


@dataclass(frozen=True, slots=True)
class SonarrDownloadPayload:
    """Sonarr 剧集下载/导入完成载荷（SONARR_DOWNLOAD）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SONARR_DOWNLOAD

    server_name: str
    series_title: str
    episodes: Sequence[SonarrEpisode | EpisodeDetail | Mapping[str, Any]] = ()
    quality: str = ""
    custom_format_score: int | None = None
    custom_formats: Sequence[str] = ()
    is_upgrade: bool = False
    size_bytes: int | None = None
    release_group: str = ""
    year: int | None = None
    genres: Sequence[str] = ()
    tvdb_id: int | None = None
    tmdb_id: int | None = None
    imdb_id: str | None = None
    download_client: str = ""
    media_spec: MediaTechSpec | None = None
    previous_quality: str = ""
    previous_size_bytes: int | None = None
    images: Sequence[MediaCover] = ()
    image: Any = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: SonarrWebhookDownloadPayload,
        *,
        server_name: str = "",
        image: Any = None,
    ) -> SonarrDownloadPayload:
        """从 ``SonarrWebhookDownloadPayload`` 构造强类型渲染载荷。"""
        primary_file = payload.episodeFile or (
            payload.episodeFiles[0] if payload.episodeFiles else None
        )
        total_size = (
            sum(f.size for f in payload.episodeFiles)
            if payload.episodeFiles
            else (
                getattr(primary_file, "size", None)
                if primary_file is not None
                else None
            )
        )
        deleted_files = getattr(payload, "deletedFiles", None) or ()
        prev_quality = getattr(deleted_files[0], "quality", "") if deleted_files else ""
        prev_size = (
            sum(getattr(f, "size", 0) or 0 for f in deleted_files)
            if deleted_files
            else None
        )
        cf_score, cf_names = _extract_custom_format_fields(
            getattr(payload, "customFormatInfo", None)
        )
        series = payload.series
        return cls(
            server_name=server_name
            or getattr(payload, "instanceName", None)
            or "Sonarr",
            series_title=series.title,
            episodes=payload.episodes,
            quality=(
                getattr(primary_file, "quality", "") or ""
                if primary_file is not None
                else ""
            ),
            custom_format_score=cf_score,
            custom_formats=cf_names,
            is_upgrade=bool(getattr(payload, "isUpgrade", False)),
            size_bytes=total_size,
            release_group=(
                (getattr(primary_file, "releaseGroup", None) or "")
                if primary_file is not None
                else ""
            ),
            year=getattr(series, "year", None) or None,
            genres=getattr(series, "genres", ()) or (),
            tvdb_id=getattr(series, "tvdbId", None) or None,
            tmdb_id=getattr(series, "tmdbId", None) or None,
            imdb_id=getattr(series, "imdbId", None) or None,
            download_client=getattr(payload, "downloadClient", None) or "",
            media_spec=extract_arr_media_spec(
                getattr(primary_file, "mediaInfo", None)
                if primary_file is not None
                else None
            ),
            previous_quality=prev_quality,
            previous_size_bytes=prev_size,
            images=getattr(series, "images", ()) or (),
            image=image,
        )


@dataclass(frozen=True, slots=True)
class SonarrSeriesAddPayload:
    """Sonarr 新增订阅剧集载荷（SONARR_SERIES_ADD）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SONARR_SERIES_ADD

    server_name: str
    title: str
    year: int | None = None
    genres: Sequence[str] = ()
    path: str = ""
    tvdb_id: int | None = None
    tmdb_id: int | None = None
    imdb_id: str | None = None
    tags: Sequence[str] = ()
    overview: str | None = None
    images: Sequence[MediaCover] = ()
    image: Any = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: SonarrWebhookSeriesAddPayload,
        *,
        server_name: str = "",
        image: Any = None,
    ) -> SonarrSeriesAddPayload:
        """从 ``SonarrWebhookSeriesAddPayload`` 构造强类型渲染载荷。"""
        return cls(
            server_name=server_name or payload.instanceName or "Sonarr",
            title=payload.series.title,
            year=payload.series.year or None,
            genres=payload.series.genres,
            path=payload.series.path,
            tvdb_id=payload.series.tvdbId or None,
            tmdb_id=payload.series.tmdbId or None,
            imdb_id=payload.series.imdbId or None,
            tags=payload.series.tags,
            overview=payload.series.overview,
            images=payload.series.images,
            image=image,
        )


@dataclass(frozen=True, slots=True)
class SonarrGrabPayload:
    """Sonarr 剧集资源抓取载荷（SONARR_GRAB）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SONARR_GRAB

    server_name: str
    series_title: str
    episodes: Sequence[SonarrEpisode | EpisodeDetail | Mapping[str, Any]] = ()
    release_title: str = ""
    quality: str = ""
    indexer: str = ""
    size_bytes: int | None = None
    download_client: str = ""
    release_group: str = ""
    release_type: str = ""
    indexer_flags: Sequence[str] = ()
    year: int | None = None
    tvdb_id: int | None = None
    tmdb_id: int | None = None
    imdb_id: str | None = None
    custom_format_score: int | None = None
    custom_formats: Sequence[str] = ()
    images: Sequence[MediaCover] = ()
    image: Any = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: SonarrWebhookGrabPayload,
        *,
        server_name: str = "",
        image: Any = None,
    ) -> SonarrGrabPayload:
        """从 ``SonarrWebhookGrabPayload`` 构造强类型渲染载荷。"""
        cf_score, cf_names = _extract_custom_format_fields(payload.customFormatInfo)
        return cls(
            server_name=server_name or payload.instanceName or "Sonarr",
            series_title=payload.series.title,
            episodes=payload.episodes,
            release_title=payload.release.releaseTitle or "",
            quality=payload.release.quality or "",
            indexer=payload.release.indexer or "",
            size_bytes=payload.release.size,
            download_client=payload.downloadClient or "",
            release_group=payload.release.releaseGroup or "",
            release_type=payload.release.releaseType or "",
            indexer_flags=tuple(payload.release.indexerFlags),
            year=payload.series.year or None,
            tvdb_id=payload.series.tvdbId or None,
            tmdb_id=payload.series.tmdbId or None,
            imdb_id=payload.series.imdbId or None,
            custom_format_score=cf_score
            if cf_score is not None
            else payload.release.customFormatScore,
            custom_formats=cf_names or tuple(payload.release.customFormats),
            images=payload.series.images,
            image=image,
        )


@dataclass(frozen=True, slots=True)
class SonarrRenamePayload:
    """Sonarr 剧集文件重命名载荷（SONARR_RENAME）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SONARR_RENAME

    server_name: str
    series_title: str
    year: int | None = None
    tvdb_id: int | None = None
    tmdb_id: int | None = None
    imdb_id: str | None = None
    renamed_count: int = 0
    renamed_files: Sequence[str] = ()
    rename_pairs: Sequence[tuple[str, str]] = ()
    images: Sequence[MediaCover] = ()
    image: Any = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: SonarrWebhookRenamePayload,
        *,
        server_name: str = "",
        image: Any = None,
    ) -> SonarrRenamePayload:
        """从 ``SonarrWebhookRenamePayload`` 构造强类型渲染载荷。"""
        files = [f.relativePath for f in payload.renamedEpisodeFiles]
        pairs = [
            (f.previousRelativePath, f.relativePath)
            for f in payload.renamedEpisodeFiles
        ]
        return cls(
            server_name=server_name or payload.instanceName or "Sonarr",
            series_title=payload.series.title,
            year=payload.series.year or None,
            tvdb_id=payload.series.tvdbId or None,
            tmdb_id=payload.series.tmdbId or None,
            imdb_id=payload.series.imdbId or None,
            renamed_count=len(files),
            renamed_files=files,
            rename_pairs=pairs,
            images=payload.series.images,
            image=image,
        )


@dataclass(frozen=True, slots=True)
class SonarrDeletePayload:
    """Sonarr 剧集或剧集文件删除载荷（SONARR_DELETE）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.SONARR_DELETE

    server_name: str
    series_title: str
    year: int | None = None
    tvdb_id: int | None = None
    tmdb_id: int | None = None
    imdb_id: str | None = None
    delete_scope: Literal["series", "episode_file"] = "series"
    episodes: Sequence[SonarrEpisode | EpisodeDetail | Mapping[str, Any]] = ()
    file_path: str = ""
    quality: str = ""
    size_bytes: int | None = None
    delete_reason: str = ""
    deleted_files: bool = False
    images: Sequence[MediaCover] = ()
    image: Any = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: SonarrWebhookSeriesDeletePayload | SonarrWebhookEpisodeDeletePayload,
        *,
        server_name: str = "",
        image: Any = None,
    ) -> SonarrDeletePayload:
        """从 Sonarr 删除 Webhook 载荷构造强类型渲染载荷。"""
        base_server = server_name or payload.instanceName or "Sonarr"
        if isinstance(payload, SonarrWebhookEpisodeDeletePayload):
            return cls(
                server_name=base_server,
                series_title=payload.series.title,
                year=payload.series.year or None,
                tvdb_id=payload.series.tvdbId or None,
                tmdb_id=payload.series.tmdbId or None,
                imdb_id=payload.series.imdbId or None,
                delete_scope="episode_file",
                episodes=payload.episodes,
                file_path=payload.episodeFile.relativePath or payload.episodeFile.path,
                quality=payload.episodeFile.quality or "",
                size_bytes=payload.episodeFile.size,
                delete_reason=payload.deleteReason,
                deleted_files=True,
                images=payload.series.images,
                image=image,
            )
        return cls(
            server_name=base_server,
            series_title=payload.series.title,
            year=payload.series.year or None,
            tvdb_id=payload.series.tvdbId or None,
            tmdb_id=payload.series.tmdbId or None,
            imdb_id=payload.series.imdbId or None,
            delete_scope="series",
            deleted_files=payload.deletedFiles,
            images=payload.series.images,
            image=image,
        )


@dataclass(frozen=True, slots=True)
class RadarrDownloadPayload:
    """Radarr 电影下载/升级入库载荷（RADARR_DOWNLOAD）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.RADARR_DOWNLOAD

    server_name: str
    title: str
    year: int | None = None
    quality: str = ""
    size_bytes: int | None = None
    custom_format_score: int | None = None
    custom_formats: Sequence[str] = ()
    is_upgrade: bool = False
    overview: str | None = None
    tmdb_id: int | None = None
    imdb_id: str | None = None
    genres: Sequence[str] = ()
    release_group: str = ""
    download_client: str = ""
    media_spec: MediaTechSpec | None = None
    previous_quality: str = ""
    previous_size_bytes: int | None = None
    images: Sequence[MediaCover] = ()
    image: Any = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: RadarrWebhookDownloadPayload,
        *,
        server_name: str = "",
        image: Any = None,
    ) -> RadarrDownloadPayload:
        """从 ``RadarrWebhookDownloadPayload`` 构造强类型渲染载荷。"""
        cf_score, cf_names = _extract_custom_format_fields(
            getattr(payload, "customFormatInfo", None)
        )
        deleted_files = getattr(payload, "deletedFiles", None) or ()
        prev_quality = getattr(deleted_files[0], "quality", "") if deleted_files else ""
        prev_size = (
            sum(getattr(f, "size", 0) or 0 for f in deleted_files)
            if deleted_files
            else None
        )
        movie = payload.movie
        movie_file = payload.movieFile
        return cls(
            server_name=server_name
            or getattr(payload, "instanceName", None)
            or "Radarr",
            title=movie.title,
            year=getattr(movie, "year", None) or None,
            quality=getattr(movie_file, "quality", "") or "",
            size_bytes=getattr(movie_file, "size", None),
            custom_format_score=cf_score,
            custom_formats=cf_names,
            is_upgrade=bool(getattr(payload, "isUpgrade", False)),
            overview=getattr(movie, "overview", None),
            tmdb_id=getattr(movie, "tmdbId", None) or None,
            imdb_id=getattr(movie, "imdbId", None) or None,
            genres=getattr(movie, "genres", ()) or (),
            release_group=getattr(movie_file, "releaseGroup", None) or "",
            download_client=getattr(payload, "downloadClient", None) or "",
            media_spec=extract_arr_media_spec(getattr(movie_file, "mediaInfo", None)),
            previous_quality=prev_quality,
            previous_size_bytes=prev_size,
            images=getattr(movie, "images", ()) or (),
            image=image,
        )


@dataclass(frozen=True, slots=True)
class RadarrMovieAddPayload:
    """Radarr 新增订阅电影载荷（RADARR_MOVIE_ADD）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.RADARR_MOVIE_ADD

    server_name: str
    title: str
    year: int | None = None
    genres: Sequence[str] = ()
    overview: str | None = None
    tmdb_id: int | None = None
    imdb_id: str | None = None
    tags: Sequence[str] = ()
    folder_path: str = ""
    add_method: str = ""
    images: Sequence[MediaCover] = ()
    image: Any = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: RadarrWebhookAddedPayload,
        *,
        server_name: str = "",
        image: Any = None,
    ) -> RadarrMovieAddPayload:
        """从 ``RadarrWebhookAddedPayload`` 构造强类型渲染载荷。"""
        return cls(
            server_name=server_name or payload.instanceName or "Radarr",
            title=payload.movie.title,
            year=payload.movie.year or None,
            genres=payload.movie.genres,
            overview=payload.movie.overview,
            tmdb_id=payload.movie.tmdbId or None,
            imdb_id=payload.movie.imdbId or None,
            tags=payload.movie.tags,
            folder_path=payload.movie.folderPath,
            add_method=payload.addMethod,
            images=payload.movie.images,
            image=image,
        )


@dataclass(frozen=True, slots=True)
class RadarrGrabPayload:
    """Radarr 电影资源抓取载荷（RADARR_GRAB）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.RADARR_GRAB

    server_name: str
    title: str
    year: int | None = None
    release_title: str = ""
    quality: str = ""
    indexer: str = ""
    size_bytes: int | None = None
    download_client: str = ""
    release_group: str = ""
    indexer_flags: Sequence[str] = ()
    tmdb_id: int | None = None
    imdb_id: str | None = None
    custom_format_score: int | None = None
    custom_formats: Sequence[str] = ()
    images: Sequence[MediaCover] = ()
    image: Any = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: RadarrWebhookGrabPayload,
        *,
        server_name: str = "",
        image: Any = None,
    ) -> RadarrGrabPayload:
        """从 ``RadarrWebhookGrabPayload`` 构造强类型渲染载荷。"""
        cf_score, cf_names = _extract_custom_format_fields(payload.customFormatInfo)
        return cls(
            server_name=server_name or payload.instanceName or "Radarr",
            title=payload.movie.title,
            year=payload.movie.year or payload.remoteMovie.year or None,
            release_title=payload.release.releaseTitle or "",
            quality=payload.release.quality or "",
            indexer=payload.release.indexer or "",
            size_bytes=payload.release.size,
            download_client=payload.downloadClient or "",
            release_group=payload.release.releaseGroup or "",
            indexer_flags=tuple(payload.release.indexerFlags),
            tmdb_id=payload.movie.tmdbId or payload.remoteMovie.tmdbId or None,
            imdb_id=payload.movie.imdbId or payload.remoteMovie.imdbId or None,
            custom_format_score=cf_score
            if cf_score is not None
            else payload.release.customFormatScore,
            custom_formats=cf_names or tuple(payload.release.customFormats),
            images=payload.movie.images,
            image=image,
        )


@dataclass(frozen=True, slots=True)
class RadarrRenamePayload:
    """Radarr 电影文件重命名载荷（RADARR_RENAME）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.RADARR_RENAME

    server_name: str
    title: str
    year: int | None = None
    tmdb_id: int | None = None
    imdb_id: str | None = None
    renamed_count: int = 0
    renamed_files: Sequence[str] = ()
    rename_pairs: Sequence[tuple[str, str]] = ()
    images: Sequence[MediaCover] = ()
    image: Any = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: RadarrWebhookRenamePayload,
        *,
        server_name: str = "",
        image: Any = None,
    ) -> RadarrRenamePayload:
        """从 ``RadarrWebhookRenamePayload`` 构造强类型渲染载荷。"""
        files = [f.relativePath for f in payload.renamedMovieFiles]
        pairs = [
            (f.previousRelativePath, f.relativePath) for f in payload.renamedMovieFiles
        ]
        return cls(
            server_name=server_name or payload.instanceName or "Radarr",
            title=payload.movie.title,
            year=payload.movie.year or None,
            tmdb_id=payload.movie.tmdbId or None,
            imdb_id=payload.movie.imdbId or None,
            renamed_count=len(files),
            renamed_files=files,
            rename_pairs=pairs,
            images=payload.movie.images,
            image=image,
        )


@dataclass(frozen=True, slots=True)
class RadarrDeletePayload:
    """Radarr 电影或电影文件删除载荷（RADARR_DELETE）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.RADARR_DELETE

    server_name: str
    title: str
    year: int | None = None
    tmdb_id: int | None = None
    imdb_id: str | None = None
    delete_scope: Literal["movie", "movie_file"] = "movie"
    file_path: str = ""
    quality: str = ""
    size_bytes: int | None = None
    delete_reason: str = ""
    deleted_files: bool = False
    images: Sequence[MediaCover] = ()
    image: Any = None
    action_url: str | None = None

    @classmethod
    def from_webhook(
        cls,
        payload: RadarrWebhookMovieDeletePayload | RadarrWebhookMovieFileDeletePayload,
        *,
        server_name: str = "",
        image: Any = None,
    ) -> RadarrDeletePayload:
        """从 Radarr 删除 Webhook 载荷构造强类型渲染载荷。"""
        base_server = server_name or payload.instanceName or "Radarr"
        if isinstance(payload, RadarrWebhookMovieFileDeletePayload):
            return cls(
                server_name=base_server,
                title=payload.movie.title,
                year=payload.movie.year or None,
                tmdb_id=payload.movie.tmdbId or None,
                imdb_id=payload.movie.imdbId or None,
                delete_scope="movie_file",
                file_path=payload.movieFile.relativePath or payload.movieFile.path,
                quality=payload.movieFile.quality or "",
                size_bytes=payload.movieFile.size,
                delete_reason=payload.deleteReason,
                deleted_files=True,
                images=payload.movie.images,
                image=image,
            )
        return cls(
            server_name=base_server,
            title=payload.movie.title,
            year=payload.movie.year or None,
            tmdb_id=payload.movie.tmdbId or None,
            imdb_id=payload.movie.imdbId or None,
            delete_scope="movie",
            size_bytes=payload.movieFolderSize,
            deleted_files=payload.deletedFiles,
            images=payload.movie.images,
            image=image,
        )


def _format_arr_download_quality_lines(
    *,
    is_upgrade: bool,
    quality: str,
    size_bytes: int | None,
    previous_quality: str = "",
    previous_size_bytes: int | None = None,
    release_group: str = "",
    download_client: str = "",
) -> str:
    """渲染 Sonarr/Radarr 下载或洗版卡片的紧凑画质、体积、洗版对比与发布组/下载器信息行。"""
    lines: list[str] = []
    size_str = format_traffic_bytes(size_bytes) if size_bytes and size_bytes > 0 else ""
    if is_upgrade:
        if previous_quality or (previous_size_bytes and previous_size_bytes > 0):
            prev_parts = []
            if previous_quality:
                prev_parts.append(
                    TelegramMessage.render_html(t"<code>{previous_quality}</code>")
                )
            if previous_size_bytes and previous_size_bytes > 0:
                prev_parts.append(
                    TelegramMessage.render_html(
                        t"({format_traffic_bytes(previous_size_bytes)})"
                    )
                )
            new_parts = []
            if quality:
                new_parts.append(TelegramMessage.render_html(t"<code>{quality}</code>"))
            if size_str:
                new_parts.append(TelegramMessage.render_html(t"({size_str})"))
            prev_text = " ".join(prev_parts) or "旧版"
            new_text = " ".join(new_parts) or "新版"
            lines.append(f"✨ <b>画质洗版升级</b>: {prev_text} ➔ {new_text}")
        else:
            lines.append("✨ <b>画质洗版升级</b>")
            q_parts: list[str] = []
            if quality:
                q_parts.append(
                    TelegramMessage.render_html(
                        t"📀 <b>质量</b>: <code>{quality}</code>"
                    )
                )
            if size_str:
                q_parts.append(
                    TelegramMessage.render_html(t"📦 <code>{size_str}</code>")
                )
            if q_parts:
                lines.append(" · ".join(q_parts))
    else:
        q_parts = []
        if quality:
            q_parts.append(
                TelegramMessage.render_html(t"📀 <b>质量</b>: <code>{quality}</code>")
            )
        if size_str:
            q_parts.append(TelegramMessage.render_html(t"📦 <code>{size_str}</code>"))
        if q_parts:
            lines.append(" · ".join(q_parts))

    meta_parts: list[str] = []
    if release_group:
        meta_parts.append(
            TelegramMessage.render_html(
                t"🏷️ <b>发布组</b>: <code>{release_group}</code>"
            )
        )
    if download_client:
        meta_parts.append(
            TelegramMessage.render_html(
                t"⚙️ <b>下载器</b>: <code>{download_client}</code>"
            )
        )
    if meta_parts:
        lines.append(" · ".join(meta_parts))
    return "\n".join(lines)


def _render_sonarr_download(payload: SonarrDownloadPayload) -> RenderedNotification:
    """按 Notifiarr 紧凑卡片风格渲染 SONARR_DOWNLOAD 剧集下载/洗版通知。"""
    year_part = _format_year_part(payload.year)
    episodes = _normalize_episodes(payload.episodes)
    ep_block = _format_episodes_html(episodes)
    quality_block = _format_arr_download_quality_lines(
        is_upgrade=payload.is_upgrade,
        quality=payload.quality,
        size_bytes=payload.size_bytes,
        previous_quality=payload.previous_quality,
        previous_size_bytes=payload.previous_size_bytes,
        release_group=payload.release_group,
        download_client=payload.download_client,
    )
    spec_block = _format_media_spec_lines(payload.media_spec)
    cf_block = _render_custom_format_html(
        payload.custom_format_score, payload.custom_formats
    )
    links_line = _build_arr_links_line(
        "series",
        tmdb_id=payload.tmdb_id,
        tvdb_id=payload.tvdb_id,
        imdb_id=payload.imdb_id,
    )
    header_emoji = "⬆️" if payload.is_upgrade else "📥"
    header_text = "剧集洗版升级" if payload.is_upgrade else "剧集下载完成"
    tag_suffix = "#洗版升级" if payload.is_upgrade else "#下载完成"
    html_text = _join_card_sections(
        TelegramMessage.render_html(t"{header_emoji} <b>{header_text}</b>"),
        [
            TelegramMessage.render_html(
                t"📺 <b>剧集</b>: <b>{payload.series_title}</b>{year_part}"
            ),
            ep_block,
            quality_block,
            spec_block,
            cf_block,
            links_line,
        ],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #Sonarr {tag_suffix}"
        ),
    )
    return _make_rendered(
        NotificationEvent.SONARR_DOWNLOAD,
        title=f"{header_text}：{payload.series_title}{year_part}",
        telegram_html=html_text,
        image=payload.image or extract_arr_poster_url(payload.images),
        action_url=payload.action_url,
    )


def _render_sonarr_series_add(
    payload: SonarrSeriesAddPayload,
) -> RenderedNotification:
    """按 Notifiarr 紧凑卡片风格渲染 SONARR_SERIES_ADD 新增订阅剧集通知。"""
    year_part = _format_year_part(payload.year)
    genres_text = " / ".join(_normalize_genres(payload.genres))
    tags_text = " ".join(
        TelegramMessage.render_html(t"<code>{str(tg).strip()}</code>")
        for tg in payload.tags
        if str(tg).strip()
    )
    genre_parts: list[str] = []
    if genres_text:
        genre_parts.append(TelegramMessage.render_html(t"🏷️ <b>类型</b>: {genres_text}"))
    if tags_text:
        genre_parts.append(f"🔖 {tags_text}")
    genres_line = " · ".join(genre_parts)
    path_line = (
        TelegramMessage.render_html(t"📁 <b>路径</b>: <code>{payload.path}</code>")
        if payload.path
        else ""
    )
    overview_block = _format_expandable_quote(payload.overview, limit=200, prefix="📝 ")
    links_line = _build_arr_links_line(
        "series",
        tmdb_id=payload.tmdb_id,
        tvdb_id=payload.tvdb_id,
        imdb_id=payload.imdb_id,
    )
    html_text = _join_card_sections(
        "📺 <b>新增订阅剧集</b>",
        [
            TelegramMessage.render_html(
                t"🎬 <b>标题</b>: <b>{payload.title}</b>{year_part}"
            ),
            genres_line,
            path_line,
            links_line,
            overview_block,
        ],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #Sonarr #新订阅"
        ),
    )
    return _make_rendered(
        NotificationEvent.SONARR_SERIES_ADD,
        title=f"新增订阅剧集：{payload.title}{year_part}",
        telegram_html=html_text,
        image=payload.image or extract_arr_poster_url(payload.images),
        action_url=payload.action_url,
    )


def _render_arr_grab_card(
    event: NotificationEvent,
    *,
    header: str,
    title_emoji: str,
    title_label: str,
    subject_title: str,
    year_part: str,
    server_name: str,
    hashtag: str,
    item_type: str,
    episodes: list[EpisodeDetail] | None = None,
    release_title: str = "",
    quality: str = "",
    indexer: str = "",
    size_bytes: int | None = None,
    download_client: str = "",
    release_group: str = "",
    release_type: str = "",
    indexer_flags: Sequence[str] = (),
    tmdb_id: int | None = None,
    tvdb_id: int | None = None,
    imdb_id: str | None = None,
    cf_score: int | None = None,
    cf_formats: Sequence[str] = (),
    image: Any = None,
    action_url: str | None = None,
) -> RenderedNotification:
    """按 Notifiarr 紧凑卡片风格共享渲染 Sonarr/Radarr 资源抓取通知卡片。"""
    ep_block = _format_episodes_html(episodes) if episodes else ""
    release_type_badge = _format_sonarr_release_type(release_type)
    header_full = f"{header} · {release_type_badge}" if release_type_badge else header

    q_parts: list[str] = []
    if quality:
        q_parts.append(
            TelegramMessage.render_html(t"📀 <b>质量</b>: <code>{quality}</code>")
        )
    if size_bytes and size_bytes > 0:
        q_parts.append(
            TelegramMessage.render_html(
                t"📦 <code>{format_traffic_bytes(size_bytes)}</code>"
            )
        )
    if release_group:
        q_parts.append(TelegramMessage.render_html(t"🏷️ <code>{release_group}</code>"))
    quality_line = " · ".join(q_parts)

    src_parts: list[str] = []
    if indexer:
        src_parts.append(
            TelegramMessage.render_html(t"🌐 <b>站点</b>: <code>{indexer}</code>")
        )
    if download_client:
        src_parts.append(
            TelegramMessage.render_html(
                t"⚙️ <b>下载器</b>: <code>{download_client}</code>"
            )
        )
    clean_flags = [str(fl).strip() for fl in indexer_flags if str(fl).strip()]
    if clean_flags:
        flags_str = " ".join(
            TelegramMessage.render_html(t"<code>{fl}</code>") for fl in clean_flags[:3]
        )
        src_parts.append(f"🚩 {flags_str}")
    source_line = " · ".join(src_parts)

    cf_block = _render_custom_format_html(cf_score, cf_formats)
    links_line = _build_arr_links_line(
        item_type, tmdb_id=tmdb_id, tvdb_id=tvdb_id, imdb_id=imdb_id
    )
    release_block = _format_expandable_quote(release_title, limit=180, prefix="📄 ")

    html_text = _join_card_sections(
        TelegramMessage.render_html(t"🧲 <b>{header_full}</b>"),
        [
            TelegramMessage.render_html(
                t"{title_emoji} <b>{title_label}</b>: <b>{subject_title}</b>{year_part}"
            ),
            ep_block,
            quality_line,
            source_line,
            cf_block,
            links_line,
            release_block,
        ],
        TelegramMessage.render_html(t"🖥️ <code>{server_name}</code> · {hashtag}"),
    )
    return _make_rendered(
        event,
        title=f"{header}：{subject_title}{year_part}",
        telegram_html=html_text,
        image=image,
        action_url=action_url,
    )


def _render_arr_rename_card(
    event: NotificationEvent,
    *,
    subject_emoji: str,
    subject_label: str,
    subject_title: str,
    year_part: str,
    renamed_count: int,
    renamed_files: Sequence[str],
    rename_pairs: Sequence[tuple[str, str]],
    server_name: str,
    hashtag: str,
    item_type: str,
    tmdb_id: int | None = None,
    tvdb_id: int | None = None,
    imdb_id: str | None = None,
    image: Any = None,
    action_url: str | None = None,
) -> RenderedNotification:
    """按 Notifiarr 紧凑卡片风格共享渲染 Sonarr/Radarr 文件重命名通知卡片。"""
    preview: list[str] = []
    if rename_pairs:
        for old_p, new_p in list(rename_pairs)[:5]:
            old_name = _truncate_text(old_p, 70)
            new_name = _truncate_text(new_p, 70)
            if old_name and new_name:
                preview.append(
                    TelegramMessage.render_html(
                        t"• <code>{old_name}</code> ➔ <code>{new_name}</code>"
                    )
                )
            elif new_name:
                preview.append(
                    TelegramMessage.render_html(t"• <code>{new_name}</code>")
                )
        total_items = len(rename_pairs)
    else:
        for f in list(renamed_files)[:5]:
            if str(f).strip():
                preview.append(
                    TelegramMessage.render_html(
                        t"• <code>{_truncate_text(f, 120)}</code>"
                    )
                )
        total_items = len(renamed_files)

    if total_items > 5:
        preview.append(
            TelegramMessage.render_html(t"… 其余 {total_items - 5} 个文件已省略")
        )
    files_block = (
        f"<blockquote expandable>{'\n'.join(preview)}</blockquote>" if preview else ""
    )
    count_value = renamed_count or total_items
    links_line = _build_arr_links_line(
        item_type, tmdb_id=tmdb_id, tvdb_id=tvdb_id, imdb_id=imdb_id
    )
    html_text = _join_card_sections(
        "✏️ <b>媒体文件已重命名</b>",
        [
            TelegramMessage.render_html(
                t"{subject_emoji} <b>{subject_label}</b>: <b>{subject_title}</b>{year_part}"
            ),
            TelegramMessage.render_html(
                t"📄 <b>变更文件</b>: <code>{count_value}</code> 个"
            ),
            files_block,
            links_line,
        ],
        TelegramMessage.render_html(t"🖥️ <code>{server_name}</code> · {hashtag}"),
    )
    return _make_rendered(
        event,
        title=f"文件重命名：{subject_title}{year_part}",
        telegram_html=html_text,
        image=image,
        action_url=action_url,
    )


def _render_arr_delete_card(
    event: NotificationEvent,
    *,
    header: str,
    subject_emoji: str,
    subject_label: str,
    subject_title: str,
    year_part: str,
    server_name: str,
    hashtag: str,
    item_type: str,
    episodes: list[EpisodeDetail] | None = None,
    file_path: str = "",
    quality: str = "",
    size_bytes: int | None = None,
    delete_reason: str = "",
    deleted_files: bool = False,
    tmdb_id: int | None = None,
    tvdb_id: int | None = None,
    imdb_id: str | None = None,
    image: Any = None,
    action_url: str | None = None,
) -> RenderedNotification:
    """按 Notifiarr 紧凑卡片风格共享渲染 Sonarr/Radarr 媒体或文件删除通知卡片。"""
    ep_block = _format_episodes_html(episodes) if episodes else ""

    meta_parts: list[str] = []
    if quality:
        meta_parts.append(
            TelegramMessage.render_html(t"📀 <b>质量</b>: <code>{quality}</code>")
        )
    if size_bytes and size_bytes > 0:
        meta_parts.append(
            TelegramMessage.render_html(
                t"📦 <code>{format_traffic_bytes(size_bytes)}</code>"
            )
        )
    disk_text = "已同步删除" if deleted_files else "保留磁盘文件"
    meta_parts.append(TelegramMessage.render_html(t"💾 <code>{disk_text}</code>"))
    meta_line = " · ".join(meta_parts)

    reason_text = _format_arr_delete_reason(delete_reason)
    reason_line = (
        TelegramMessage.render_html(t"📌 <b>原因</b>: <code>{reason_text}</code>")
        if reason_text
        else ""
    )
    path_line = (
        TelegramMessage.render_html(
            t"📁 <b>文件</b>: <code>{_truncate_text(file_path, 160)}</code>"
        )
        if file_path
        else ""
    )
    links_line = _build_arr_links_line(
        item_type, tmdb_id=tmdb_id, tvdb_id=tvdb_id, imdb_id=imdb_id
    )
    html_text = _join_card_sections(
        TelegramMessage.render_html(t"🗑️ <b>{header}</b>"),
        [
            TelegramMessage.render_html(
                t"{subject_emoji} <b>{subject_label}</b>: <b>{subject_title}</b>{year_part}"
            ),
            ep_block,
            meta_line,
            reason_line,
            path_line,
            links_line,
        ],
        TelegramMessage.render_html(t"🖥️ <code>{server_name}</code> · {hashtag}"),
    )
    return _make_rendered(
        event,
        title=f"{header}：{subject_title}{year_part}",
        telegram_html=html_text,
        image=image,
        action_url=action_url,
    )


def _render_sonarr_grab(payload: SonarrGrabPayload) -> RenderedNotification:
    """渲染 SONARR_GRAB 剧集抓取通知。"""
    return _render_arr_grab_card(
        NotificationEvent.SONARR_GRAB,
        header="剧集资源已抓取",
        title_emoji="📺",
        title_label="剧集",
        subject_title=payload.series_title,
        year_part=_format_year_part(payload.year),
        server_name=payload.server_name,
        hashtag="#Sonarr #抓取",
        item_type="series",
        episodes=_normalize_episodes(payload.episodes),
        release_title=payload.release_title,
        quality=payload.quality,
        indexer=payload.indexer,
        size_bytes=payload.size_bytes,
        download_client=payload.download_client,
        release_group=payload.release_group,
        release_type=payload.release_type,
        indexer_flags=payload.indexer_flags,
        tmdb_id=payload.tmdb_id,
        tvdb_id=payload.tvdb_id,
        imdb_id=payload.imdb_id,
        cf_score=payload.custom_format_score,
        cf_formats=payload.custom_formats,
        image=payload.image or extract_arr_poster_url(payload.images),
        action_url=payload.action_url,
    )


def _render_sonarr_rename(payload: SonarrRenamePayload) -> RenderedNotification:
    """渲染 SONARR_RENAME 剧集重命名通知。"""
    return _render_arr_rename_card(
        NotificationEvent.SONARR_RENAME,
        subject_emoji="📺",
        subject_label="剧集",
        subject_title=payload.series_title,
        year_part=_format_year_part(payload.year),
        renamed_count=payload.renamed_count,
        renamed_files=payload.renamed_files,
        rename_pairs=payload.rename_pairs,
        server_name=payload.server_name,
        hashtag="#Sonarr #重命名",
        item_type="series",
        tmdb_id=payload.tmdb_id,
        tvdb_id=payload.tvdb_id,
        imdb_id=payload.imdb_id,
        image=payload.image or extract_arr_poster_url(payload.images),
        action_url=payload.action_url,
    )


def _render_sonarr_delete(payload: SonarrDeletePayload) -> RenderedNotification:
    """渲染 SONARR_DELETE 剧集或单集文件删除通知。"""
    header = (
        "剧集文件已删除" if payload.delete_scope == "episode_file" else "订阅剧集已删除"
    )
    return _render_arr_delete_card(
        NotificationEvent.SONARR_DELETE,
        header=header,
        subject_emoji="📺",
        subject_label="剧集",
        subject_title=payload.series_title,
        year_part=_format_year_part(payload.year),
        server_name=payload.server_name,
        hashtag="#Sonarr #删除",
        item_type="series",
        episodes=_normalize_episodes(payload.episodes),
        file_path=payload.file_path,
        quality=payload.quality,
        size_bytes=payload.size_bytes,
        delete_reason=payload.delete_reason,
        deleted_files=payload.deleted_files,
        tmdb_id=payload.tmdb_id,
        tvdb_id=payload.tvdb_id,
        imdb_id=payload.imdb_id,
        image=payload.image or extract_arr_poster_url(payload.images),
        action_url=payload.action_url,
    )


def _render_radarr_download(payload: RadarrDownloadPayload) -> RenderedNotification:
    """按 Notifiarr 紧凑卡片风格渲染 RADARR_DOWNLOAD 电影下载/洗版通知。"""
    year_part = _format_year_part(payload.year)
    genres_text = " / ".join(_normalize_genres(payload.genres))
    genres_line = (
        TelegramMessage.render_html(t"🏷️ <b>类型</b>: {genres_text}")
        if genres_text
        else ""
    )
    quality_block = _format_arr_download_quality_lines(
        is_upgrade=payload.is_upgrade,
        quality=payload.quality,
        size_bytes=payload.size_bytes,
        previous_quality=payload.previous_quality,
        previous_size_bytes=payload.previous_size_bytes,
        release_group=payload.release_group,
        download_client=payload.download_client,
    )
    spec_block = _format_media_spec_lines(payload.media_spec)
    cf_block = _render_custom_format_html(
        payload.custom_format_score, payload.custom_formats
    )
    links_line = _build_arr_links_line(
        "movie", tmdb_id=payload.tmdb_id, imdb_id=payload.imdb_id
    )
    overview_block = _format_expandable_quote(payload.overview, limit=180, prefix="📝 ")
    header_emoji = "⬆️" if payload.is_upgrade else "📥"
    header_text = "电影洗版升级" if payload.is_upgrade else "电影下载完成"
    tag_suffix = "#洗版升级" if payload.is_upgrade else "#下载完成"
    html_text = _join_card_sections(
        TelegramMessage.render_html(t"{header_emoji} <b>{header_text}</b>"),
        [
            TelegramMessage.render_html(
                t"🎬 <b>标题</b>: <b>{payload.title}</b>{year_part}"
            ),
            genres_line,
            quality_block,
            spec_block,
            cf_block,
            links_line,
            overview_block,
        ],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #Radarr {tag_suffix}"
        ),
    )
    return _make_rendered(
        NotificationEvent.RADARR_DOWNLOAD,
        title=f"{header_text}：{payload.title}{year_part}",
        telegram_html=html_text,
        image=payload.image or extract_arr_poster_url(payload.images),
        action_url=payload.action_url,
    )


def _render_radarr_movie_add(payload: RadarrMovieAddPayload) -> RenderedNotification:
    """按 Notifiarr 紧凑卡片风格渲染 RADARR_MOVIE_ADD 新增订阅电影通知。"""
    year_part = _format_year_part(payload.year)
    genres_text = " / ".join(_normalize_genres(payload.genres))
    tags_text = " ".join(
        TelegramMessage.render_html(t"<code>{str(tg).strip()}</code>")
        for tg in payload.tags
        if str(tg).strip()
    )
    genre_parts: list[str] = []
    if genres_text:
        genre_parts.append(TelegramMessage.render_html(t"🏷️ <b>类型</b>: {genres_text}"))
    if tags_text:
        genre_parts.append(f"🔖 {tags_text}")
    genres_line = " · ".join(genre_parts)

    method_text = _format_arr_add_method(payload.add_method)
    method_line = (
        TelegramMessage.render_html(t"➕ <b>添加方式</b>: <code>{method_text}</code>")
        if method_text
        else ""
    )
    path_line = (
        TelegramMessage.render_html(
            t"📁 <b>路径</b>: <code>{payload.folder_path}</code>"
        )
        if payload.folder_path
        else ""
    )
    links_line = _build_arr_links_line(
        "movie", tmdb_id=payload.tmdb_id, imdb_id=payload.imdb_id
    )
    overview_block = _format_expandable_quote(payload.overview, limit=200, prefix="📝 ")
    html_text = _join_card_sections(
        "🎬 <b>新增订阅电影</b>",
        [
            TelegramMessage.render_html(
                t"🎬 <b>标题</b>: <b>{payload.title}</b>{year_part}"
            ),
            genres_line,
            method_line,
            path_line,
            links_line,
            overview_block,
        ],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #Radarr #新增订阅"
        ),
    )
    return _make_rendered(
        NotificationEvent.RADARR_MOVIE_ADD,
        title=f"新增订阅电影：{payload.title}{year_part}",
        telegram_html=html_text,
        image=payload.image or extract_arr_poster_url(payload.images),
        action_url=payload.action_url,
    )


def _render_radarr_grab(payload: RadarrGrabPayload) -> RenderedNotification:
    """渲染 RADARR_GRAB 电影资源抓取通知。"""
    year_part = _format_year_part(payload.year)
    return _render_arr_grab_card(
        NotificationEvent.RADARR_GRAB,
        header="电影资源已抓取",
        title_emoji="🎬",
        title_label="标题",
        subject_title=payload.title,
        year_part=year_part,
        server_name=payload.server_name,
        hashtag="#Radarr #抓取",
        item_type="movie",
        release_title=payload.release_title,
        quality=payload.quality,
        indexer=payload.indexer,
        size_bytes=payload.size_bytes,
        download_client=payload.download_client,
        release_group=payload.release_group,
        indexer_flags=payload.indexer_flags,
        tmdb_id=payload.tmdb_id,
        imdb_id=payload.imdb_id,
        cf_score=payload.custom_format_score,
        cf_formats=payload.custom_formats,
        image=payload.image or extract_arr_poster_url(payload.images),
        action_url=payload.action_url,
    )


def _render_radarr_rename(payload: RadarrRenamePayload) -> RenderedNotification:
    """渲染 RADARR_RENAME 电影重命名通知。"""
    return _render_arr_rename_card(
        NotificationEvent.RADARR_RENAME,
        subject_emoji="🎬",
        subject_label="电影",
        subject_title=payload.title,
        year_part=_format_year_part(payload.year),
        renamed_count=payload.renamed_count,
        renamed_files=payload.renamed_files,
        rename_pairs=payload.rename_pairs,
        server_name=payload.server_name,
        hashtag="#Radarr #重命名",
        item_type="movie",
        tmdb_id=payload.tmdb_id,
        imdb_id=payload.imdb_id,
        image=payload.image or extract_arr_poster_url(payload.images),
        action_url=payload.action_url,
    )


def _render_radarr_delete(payload: RadarrDeletePayload) -> RenderedNotification:
    """渲染 RADARR_DELETE 电影或文件删除通知。"""
    header = (
        "电影文件已删除" if payload.delete_scope == "movie_file" else "订阅电影已删除"
    )
    return _render_arr_delete_card(
        NotificationEvent.RADARR_DELETE,
        header=header,
        subject_emoji="🎬",
        subject_label="电影",
        subject_title=payload.title,
        year_part=_format_year_part(payload.year),
        server_name=payload.server_name,
        hashtag="#Radarr #删除",
        item_type="movie",
        file_path=payload.file_path,
        quality=payload.quality,
        size_bytes=payload.size_bytes,
        delete_reason=payload.delete_reason,
        deleted_files=payload.deleted_files,
        tmdb_id=payload.tmdb_id,
        imdb_id=payload.imdb_id,
        image=payload.image or extract_arr_poster_url(payload.images),
        action_url=payload.action_url,
    )

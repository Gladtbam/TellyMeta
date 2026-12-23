"""Emby / Jellyfin 入库与媒体库删除卡片。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Literal

from core.telegram_message import TelegramMessage
from models.emby import BaseItemDto as EmbyApiBaseItemDto
from models.emby_webhook import BaseItemDto as EmbyWebhookBaseItemDto
from models.events import NotificationEvent
from models.jellyfin_webhook import ItemEvent as JellyfinItemEvent
from models.nginx import format_traffic_bytes
from services.notification_renderer.base import (
    RenderedNotification,
    _format_expandable_quote,
    _format_year_part,
    _join_card_sections,
    _make_rendered,
)
from services.notification_renderer.media_common import (
    MediaTechSpec,
    _build_library_external_links,
    _build_public_media_server_item_url,
    _extract_item_size_bytes,
    _extract_provider_id_ci,
    _format_media_spec_lines,
    _format_runtime,
    _normalize_genres,
    extract_emby_media_spec,
    extract_jellyfin_extra_media_spec,
)


@dataclass(frozen=True, slots=True)
class EmbyLibraryNewPayload:
    """Emby 媒体库新入库通知载荷（EMBY_LIBRARY_NEW）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.EMBY_LIBRARY_NEW

    server_name: str
    item: EmbyWebhookBaseItemDto | EmbyApiBaseItemDto | None = None
    name: str = ""
    series_name: str | None = None
    year: int | None = None
    item_type: str = ""
    overview: str | None = None
    season_number: int | None = None
    episode_number: int | None = None
    run_time_ticks: int | None = None
    run_time: str | None = None
    community_rating: float | None = None
    critic_rating: float | None = None
    official_rating: str | None = None
    genres: Sequence[str] = ()
    media_spec: MediaTechSpec | None = None
    size_bytes: int | None = None
    tmdb_id: str | None = None
    tvdb_id: str | None = None
    imdb_id: str | None = None
    server_url: str | None = None
    item_id: str | None = None
    media_server_id: str | None = None
    image: Any = None
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class JellyfinLibraryNewPayload:
    """Jellyfin 媒体库新入库通知载荷（JELLYFIN_LIBRARY_NEW，完整支持 ItemEvent）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.JELLYFIN_LIBRARY_NEW

    server_name: str = ""
    item: JellyfinItemEvent | None = None
    name: str = ""
    series_name: str | None = None
    year: int | None = None
    item_type: str = ""
    overview: str | None = None
    season_number: int | None = None
    episode_number: int | None = None
    run_time_ticks: int | None = None
    run_time: str | None = None
    community_rating: float | None = None
    critic_rating: float | None = None
    official_rating: str | None = None
    genres: Sequence[str] = ()
    media_spec: MediaTechSpec | None = None
    size_bytes: int | None = None
    tmdb_id: str | None = None
    tvdb_id: str | None = None
    imdb_id: str | None = None
    server_url: str | None = None
    item_id: str | None = None
    media_server_id: str | None = None
    image: Any = None
    action_url: str | None = None


@dataclass(frozen=True, slots=True)
class MediaLibraryDeletedPayload:
    """Emby / Jellyfin 媒体项删除事件载荷（MEDIA_LIBRARY_DELETED）。"""

    event: ClassVar[NotificationEvent] = NotificationEvent.MEDIA_LIBRARY_DELETED

    server_name: str
    name: str
    series_name: str | None = None
    year: int | None = None
    item_type: str = ""
    item_id: str | None = None
    season_number: int | None = None
    episode_number: int | None = None
    action_url: str | None = None


def _render_library_new_card(
    event: NotificationEvent,
    *,
    server_name: str,
    server_type: Literal["emby", "jellyfin"],
    series_name: str | None,
    name: str,
    year: int | None,
    item_type: str,
    overview: str | None,
    season_number: int | None = None,
    episode_number: int | None = None,
    run_time_ticks: int | None = None,
    run_time: str | None = None,
    community_rating: float | None = None,
    critic_rating: float | None = None,
    official_rating: str | None = None,
    genres: Sequence[str] | str | None = None,
    media_spec: MediaTechSpec | None = None,
    size_bytes: int | None = None,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
    imdb_id: str | None = None,
    server_url: str | None = None,
    item_id: str | None = None,
    media_server_id: str | None = None,
    image: Any = None,
    action_url: str | None = None,
) -> RenderedNotification:
    """按 Notifiarr 紧凑卡片风格共享渲染 Emby / Jellyfin 媒体库新入库卡片。"""
    series_line = (
        TelegramMessage.render_html(t"📺 <b>剧集</b>: <b>{series_name}</b>")
        if series_name
        else ""
    )
    ep_code = (
        f"S{season_number:02d}E{episode_number:02d} "
        if season_number is not None and episode_number is not None
        else ""
    )
    year_part = _format_year_part(year)
    display_name = name or series_name or "未命名媒体"
    title_line = TelegramMessage.render_html(
        t"🎬 <b>标题</b>: <b>{ep_code}{display_name}</b>{year_part}"
    )

    normalized_genres = _normalize_genres(genres)
    genres_text = " / ".join(normalized_genres)
    if item_type and genres_text:
        type_line = TelegramMessage.render_html(
            t"🏷️ <b>类型</b>: <code>{item_type}</code> · {genres_text}"
        )
    elif item_type:
        type_line = TelegramMessage.render_html(
            t"🏷️ <b>类型</b>: <code>{item_type}</code>"
        )
    elif genres_text:
        type_line = TelegramMessage.render_html(t"🏷️ <b>类型</b>: {genres_text}")
    else:
        type_line = ""

    runtime_parts: list[str] = []
    runtime_text = _format_runtime(run_time_ticks, run_time)
    if runtime_text:
        runtime_parts.append(
            TelegramMessage.render_html(t"⏱️ <b>片长</b>: <code>{runtime_text}</code>")
        )
    clean_official = str(official_rating or "").strip()
    if clean_official:
        runtime_parts.append(
            TelegramMessage.render_html(t"🛡️ <code>{clean_official}</code>")
        )
    if size_bytes and size_bytes > 0:
        runtime_parts.append(
            TelegramMessage.render_html(
                t"📦 <code>{format_traffic_bytes(size_bytes)}</code>"
            )
        )
    runtime_line = " · ".join(runtime_parts)

    spec_block = _format_media_spec_lines(media_spec)

    rating_str = (
        f"{float(community_rating):.1f}"
        if isinstance(community_rating, (int, float))
        and not isinstance(community_rating, bool)
        and float(community_rating) > 0
        else ""
    )
    critic_str = (
        f"{round(float(critic_rating))}%"
        if isinstance(critic_rating, (int, float))
        and not isinstance(critic_rating, bool)
        and float(critic_rating) > 0
        else ""
    )
    external_links = _build_library_external_links(
        item_type,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
        imdb_id=imdb_id,
    )
    deep_url = _build_public_media_server_item_url(
        server_url,
        server_type=server_type,
        item_id=item_id,
        media_server_id=media_server_id,
    )
    if deep_url is not None:
        server_label = "Emby" if server_type == "emby" else "Jellyfin"
        external_links.append(
            TelegramMessage.render_html(t'<a href="{deep_url}">{server_label}</a>')
        )
    links_html = " · ".join(external_links)

    rating_parts: list[str] = []
    if rating_str:
        rating_parts.append(
            TelegramMessage.render_html(t"⭐ <b>评分</b>: <code>{rating_str}</code>")
        )
    if critic_str:
        rating_parts.append(
            TelegramMessage.render_html(t"🍅 <code>{critic_str}</code>")
        )
    rating_prefix = " · ".join(rating_parts)

    if rating_prefix and links_html:
        rating_link_line = f"{rating_prefix}  🔗 {links_html}"
    elif rating_prefix:
        rating_link_line = rating_prefix
    elif links_html:
        rating_link_line = f"🔗 <b>链接</b>: {links_html}"
    else:
        rating_link_line = ""

    overview_block = _format_expandable_quote(overview, limit=200, prefix="📝 ")
    html_text = _join_card_sections(
        "🆕 <b>媒体库更新</b>",
        [
            series_line,
            title_line,
            type_line,
            runtime_line,
            spec_block,
            rating_link_line,
            overview_block,
        ],
        TelegramMessage.render_html(
            t"🖥️ <b>来源</b>: <code>{server_name}</code> · #入库"
        ),
    )
    summary_title = (
        f"{series_name} - {ep_code}{display_name}{year_part}"
        if series_name
        else f"{display_name}{year_part}"
    )
    return _make_rendered(
        event,
        title=f"媒体库入库：{summary_title}",
        telegram_html=html_text,
        image=image,
        action_url=action_url,
    )


def _render_emby_library_new(payload: EmbyLibraryNewPayload) -> RenderedNotification:
    """渲染 EMBY_LIBRARY_NEW 入库通知（兼容 Webhook 与 REST API Item 模型）。"""
    item = payload.item
    name = payload.name
    series_name = payload.series_name
    year = payload.year
    item_type = payload.item_type
    overview = payload.overview
    season_num = payload.season_number
    episode_num = payload.episode_number
    run_time_ticks = payload.run_time_ticks
    community_rating = payload.community_rating
    critic_rating = payload.critic_rating
    official_rating = payload.official_rating
    genres: Sequence[str] = payload.genres
    media_spec = payload.media_spec
    size_bytes = payload.size_bytes
    tmdb_id = payload.tmdb_id
    tvdb_id = payload.tvdb_id
    imdb_id = payload.imdb_id
    item_id = payload.item_id
    media_server_id = payload.media_server_id

    if isinstance(item, EmbyWebhookBaseItemDto):
        name = name or item.name
        series_name = series_name or item.series_name
        year = year if year is not None else item.production_year
        item_type = item_type or item.type
        overview = overview if overview is not None else item.overview
        season_num = season_num if season_num is not None else item.parent_index_number
        episode_num = episode_num if episode_num is not None else item.index_number
        run_time_ticks = (
            run_time_ticks if run_time_ticks is not None else item.run_time_ticks
        )
        community_rating = (
            community_rating if community_rating is not None else item.community_rating
        )
        critic_rating = (
            critic_rating if critic_rating is not None else item.critic_rating
        )
        official_rating = official_rating or item.official_rating
        genres = genres or item.genres
        media_spec = media_spec or extract_emby_media_spec(item)
        size_bytes = (
            size_bytes if size_bytes is not None else _extract_item_size_bytes(item)
        )
        tmdb_id = tmdb_id or _extract_provider_id_ci(item.provider_ids, "tmdb")
        tvdb_id = tvdb_id or _extract_provider_id_ci(item.provider_ids, "tvdb")
        imdb_id = imdb_id or _extract_provider_id_ci(item.provider_ids, "imdb")
        item_id = item_id or item.id
        media_server_id = media_server_id or item.server_id
    elif isinstance(item, EmbyApiBaseItemDto):
        name = name or (item.Name or "")
        series_name = series_name or item.SeriesName
        year = year if year is not None else item.ProductionYear
        item_type = item_type or (item.Type or "")
        overview = overview if overview is not None else item.Overview
        season_num = season_num if season_num is not None else item.ParentIndexNumber
        episode_num = episode_num if episode_num is not None else item.IndexNumber
        run_time_ticks = (
            run_time_ticks if run_time_ticks is not None else item.RunTimeTicks
        )
        community_rating = (
            community_rating if community_rating is not None else item.CommunityRating
        )
        critic_rating = (
            critic_rating if critic_rating is not None else item.CriticRating
        )
        official_rating = official_rating or item.OfficialRating
        genres = genres or (item.Genres or ())
        media_spec = media_spec or extract_emby_media_spec(item)
        size_bytes = (
            size_bytes if size_bytes is not None else _extract_item_size_bytes(item)
        )
        tmdb_id = tmdb_id or _extract_provider_id_ci(item.ProviderIds, "tmdb")
        tvdb_id = tvdb_id or _extract_provider_id_ci(item.ProviderIds, "tvdb")
        imdb_id = imdb_id or _extract_provider_id_ci(item.ProviderIds, "imdb")
        item_id = item_id or item.Id
        media_server_id = media_server_id or item.ServerId

    return _render_library_new_card(
        NotificationEvent.EMBY_LIBRARY_NEW,
        server_name=payload.server_name,
        server_type="emby",
        series_name=series_name,
        name=name,
        year=year,
        item_type=item_type,
        overview=overview,
        season_number=season_num,
        episode_number=episode_num,
        run_time_ticks=run_time_ticks,
        run_time=payload.run_time,
        community_rating=community_rating,
        critic_rating=critic_rating,
        official_rating=official_rating,
        genres=genres,
        media_spec=media_spec,
        size_bytes=size_bytes,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
        imdb_id=imdb_id,
        server_url=payload.server_url,
        item_id=item_id,
        media_server_id=media_server_id,
        image=payload.image,
        action_url=payload.action_url,
    )


def _render_jellyfin_library_new(
    payload: JellyfinLibraryNewPayload,
) -> RenderedNotification:
    """渲染 JELLYFIN_LIBRARY_NEW 入库通知，完整消费 Jellyfin ``ItemEvent``。"""
    item = payload.item
    server_name = payload.server_name or (item.server_name if item is not None else "")
    extra_map = item.model_extra if item is not None else None
    tmdb_id = payload.tmdb_id or _extract_provider_id_ci(extra_map, "provider_tmdb")
    tvdb_id = payload.tvdb_id or _extract_provider_id_ci(extra_map, "provider_tvdb")
    imdb_id = payload.imdb_id or _extract_provider_id_ci(extra_map, "provider_imdb")
    genres: Sequence[str] | str | None = payload.genres or (
        item.genres if item is not None else None
    )
    media_spec = payload.media_spec or extract_jellyfin_extra_media_spec(extra_map)
    server_url = payload.server_url or (item.server_url if item is not None else None)
    item_id = payload.item_id or (item.item_id if item is not None else None)
    media_server_id = payload.media_server_id or (
        item.server_id if item is not None else None
    )
    return _render_library_new_card(
        NotificationEvent.JELLYFIN_LIBRARY_NEW,
        server_name=server_name or "Jellyfin",
        server_type="jellyfin",
        series_name=payload.series_name
        or (item.series_name if item is not None else None),
        name=payload.name or (item.name if item is not None else ""),
        year=payload.year
        if payload.year is not None
        else (item.year if item is not None else None),
        item_type=payload.item_type or (item.item_type if item is not None else ""),
        overview=payload.overview
        if payload.overview is not None
        else (item.overview if item is not None else None),
        season_number=payload.season_number
        if payload.season_number is not None
        else (item.season_number if item is not None else None),
        episode_number=payload.episode_number
        if payload.episode_number is not None
        else (item.episode_number if item is not None else None),
        run_time_ticks=payload.run_time_ticks
        if payload.run_time_ticks is not None
        else (item.run_time_ticks if item is not None else None),
        run_time=payload.run_time
        if payload.run_time is not None
        else (item.run_time if item is not None else None),
        community_rating=payload.community_rating,
        critic_rating=payload.critic_rating,
        official_rating=payload.official_rating,
        genres=genres,
        media_spec=media_spec,
        size_bytes=payload.size_bytes,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
        imdb_id=imdb_id,
        server_url=server_url,
        item_id=item_id,
        media_server_id=media_server_id,
        image=payload.image,
        action_url=payload.action_url,
    )


def _render_media_library_deleted(
    payload: MediaLibraryDeletedPayload,
) -> RenderedNotification:
    """按 Notifiarr 紧凑卡片风格渲染 MEDIA_LIBRARY_DELETED 媒体项删除通知。"""
    series_line = (
        TelegramMessage.render_html(t"📺 <b>剧集</b>: <b>{payload.series_name}</b>")
        if payload.series_name
        else ""
    )
    ep_code = (
        f"S{payload.season_number:02d}E{payload.episode_number:02d} "
        if payload.season_number is not None and payload.episode_number is not None
        else ""
    )
    year_part = _format_year_part(payload.year)
    meta_parts: list[str] = []
    if payload.item_type:
        meta_parts.append(
            TelegramMessage.render_html(
                t"🏷️ <b>类型</b>: <code>{payload.item_type}</code>"
            )
        )
    if payload.item_id:
        meta_parts.append(
            TelegramMessage.render_html(t"🆔 <code>{payload.item_id}</code>")
        )
    meta_line = " · ".join(meta_parts)
    html_text = _join_card_sections(
        "🗑️ <b>媒体库内容已移除</b>",
        [
            series_line,
            TelegramMessage.render_html(
                t"🎬 <b>标题</b>: <b>{ep_code}{payload.name}</b>{year_part}"
            ),
            meta_line,
        ],
        TelegramMessage.render_html(
            t"🖥️ <code>{payload.server_name}</code> · #媒体库 #删除"
        ),
    )
    return _make_rendered(
        NotificationEvent.MEDIA_LIBRARY_DELETED,
        title=f"媒体库内容已移除：{payload.name}{year_part}",
        telegram_html=html_text,
        action_url=payload.action_url,
    )

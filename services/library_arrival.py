"""影片入库：补齐通知所需的影片信息，并完成对应的求片。"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from clients.media_service import MediaService
from models.events import NotificationEvent
from models.orm import MediaRequest, ServerInstance
from models.protocols import BaseItem
from repositories.request_repo import RequestRepository
from services.notification_renderer import (
    EffectiveEconomyContext,
    MediaTechSpec,
    RequestCompletedPayload,
    extract_emby_media_spec,
)
from services.notification_service import (
    NotificationService,
    emit_notification_safely,
)
from services.request_service import (
    notify_request_followers,
    sync_request_topic_card_status,
)


@dataclass(frozen=True, slots=True)
class ArrivedItem:
    """刚入库的影片，内容来自 Webhook，缺少的部分留空。"""

    item_id: str
    item_type: str
    title: str  # 单集与季为剧名
    year: int | None = None
    series_id: str | None = None
    provider_ids: Mapping[str, Any] | None = None  # 键为 tmdb、tvdb、imdb，不区分大小写
    run_time_ticks: int | None = None
    community_rating: float | None = None
    critic_rating: float | None = None
    official_rating: str | None = None
    genres: Sequence[str] = ()
    media_spec: MediaTechSpec | None = None
    size_bytes: int | None = None

    @property
    def is_part_of_series(self) -> bool:
        """是否为单集或季；它们自带的编号属于单集，不能当作剧集编号使用。"""
        return self.item_type.strip().lower() in ("episode", "season")


@dataclass
class LibraryDetails:
    """入库通知中展示的影片信息，字段与通知载荷同名。"""

    run_time_ticks: int | None = None
    community_rating: float | None = None
    critic_rating: float | None = None
    official_rating: str | None = None
    genres: tuple[str, ...] = ()
    media_spec: MediaTechSpec | None = None
    size_bytes: int | None = None
    tmdb_id: str | None = None
    tvdb_id: str | None = None
    imdb_id: str | None = None
    image: bytes | None = None


def _read_provider_ids(
    provider_ids: Mapping[str, Any] | None,
) -> tuple[str | None, str | None, str | None]:
    """读取 TMDB、TVDB 与 IMDb 编号，键不区分大小写。"""
    found: dict[str, str] = {}
    for key, value in (provider_ids or {}).items():
        if value is not None and (text := str(value).strip()):
            found.setdefault(str(key).strip().lower(), text)
    return found.get("tmdb"), found.get("tvdb"), found.get("imdb")


def _read_numeric_ids(
    provider_ids: Mapping[str, Any] | None,
) -> tuple[int | None, int | None]:
    """读取 TMDB 与 TVDB 编号，不是正整数的视为没有。"""
    tmdb_id, tvdb_id, _ = _read_provider_ids(provider_ids)
    return _positive_int(tmdb_id), _positive_int(tvdb_id)


def _positive_int(text: str | None) -> int | None:
    return int(text) or None if text and text.isdecimal() else None


async def _safe_get_item_image(
    client: MediaService,
    item_id: str,
    *,
    fallback_item_id: str | None = None,
) -> bytes | None:
    """非致命抓取媒体项海报图片字节；主项无图时自动回退至父级剧集海报。"""
    for candidate in dict.fromkeys(filter(None, (item_id, fallback_item_id))):
        try:
            if image := await client.get_item_image(candidate, "Primary"):
                return image
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.debug("回查媒体项 {} 图片异常（已降级无图发送）: {}", candidate, exc)
    return None


async def _safe_get_item_info(client: MediaService, item_id: str) -> BaseItem | None:
    """非致命回查媒体项完整详情，供补齐外部 ID、片长、评分与流派。"""
    if not item_id:
        return None
    try:
        return await client.get_item_info(item_id)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("回查媒体项详情失败 (item_id={}): {}", item_id, exc)
        return None


def _file_size(info: BaseItem) -> int | None:
    """影片文件的大小；条目本身没有时，取第一个有大小的版本。"""
    sources = getattr(info, "MediaSources", None) or []
    sizes = (getattr(each, "Size", None) for each in (info, *sources))
    return next((size for size in sizes if size), None)


def _fill_missing(details: LibraryDetails, info: BaseItem) -> None:
    """用媒体服务器上的影片信息补齐空缺的部分。"""
    details.community_rating = (
        details.community_rating or getattr(info, "CommunityRating", None) or None
    )
    details.critic_rating = (
        details.critic_rating or getattr(info, "CriticRating", None) or None
    )
    rating = getattr(info, "OfficialRating", None) or ""
    details.official_rating = details.official_rating or rating.strip() or None
    details.genres = details.genres or tuple(
        genre.strip() for genre in info.Genres or [] if genre.strip()
    )


async def collect_library_details(
    notify_service: NotificationService,
    session: AsyncSession,
    client: MediaService,
    item: ArrivedItem,
    *,
    event: NotificationEvent,
    server_id: int,
) -> LibraryDetails:
    """整理入库通知的内容；这台服务器有人接收通知时，才去媒体服务器补齐信息与海报。"""
    tmdb_id, tvdb_id, imdb_id = _read_provider_ids(item.provider_ids)
    details = LibraryDetails(
        run_time_ticks=item.run_time_ticks,
        community_rating=item.community_rating,
        critic_rating=item.critic_rating,
        official_rating=item.official_rating,
        genres=tuple(item.genres),
        media_spec=item.media_spec,
        size_bytes=item.size_bytes,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
        imdb_id=imdb_id,
    )
    if not await notify_service.has_route_targets(
        event, server_id=server_id, session=session
    ):
        return details

    # 单集与季的评分、分级和外部链接以整部剧为准，片长与音视频规格仍用自己的
    if item.is_part_of_series and item.series_id:
        series = await _safe_get_item_info(client, item.series_id)
        if series is not None:
            _fill_missing(details, series)
            tmdb_id, tvdb_id, imdb_id = _read_provider_ids(series.ProviderIds)
            details.tmdb_id = tmdb_id or details.tmdb_id
            details.tvdb_id = tvdb_id or details.tvdb_id
            details.imdb_id = imdb_id or details.imdb_id

    is_complete = (
        details.run_time_ticks is not None
        and details.community_rating is not None
        and details.genres
        and details.media_spec is not None
        and (details.tmdb_id or details.tvdb_id or details.imdb_id)
    )
    if not is_complete:
        info = await _safe_get_item_info(client, item.item_id)
        if info is not None:
            _fill_missing(details, info)
            if details.run_time_ticks is None:
                details.run_time_ticks = getattr(info, "RunTimeTicks", None) or None
            details.media_spec = details.media_spec or extract_emby_media_spec(info)
            details.size_bytes = details.size_bytes or _file_size(info)
            tmdb_id, tvdb_id, imdb_id = _read_provider_ids(info.ProviderIds)
            details.tmdb_id = details.tmdb_id or tmdb_id
            details.tvdb_id = details.tvdb_id or tvdb_id
            details.imdb_id = details.imdb_id or imdb_id

    details.image = await _safe_get_item_image(
        client, item.item_id, fallback_item_id=item.series_id
    )
    return details


async def _identify(
    client: MediaService, item: ArrivedItem
) -> tuple[int | None, int | None, str, int | None]:
    """返回用于匹配求片的 TMDB 编号、TVDB 编号、片名与年份。"""
    title, year = item.title, item.year
    if item.is_part_of_series and item.series_id:
        series = await _safe_get_item_info(client, item.series_id)
        if series is not None:
            title = (series.Name or "").strip() or title
            year = getattr(series, "ProductionYear", None) or year
            tmdb_id, tvdb_id = _read_numeric_ids(series.ProviderIds)
            if tmdb_id or tvdb_id:
                return tmdb_id, tvdb_id, title, year

    tmdb_id, tvdb_id = _read_numeric_ids(item.provider_ids)
    if not (tmdb_id or tvdb_id):
        info = await _safe_get_item_info(client, item.item_id)
        if info is not None:
            tmdb_id, tvdb_id = _read_numeric_ids(info.ProviderIds)
    return tmdb_id, tvdb_id, title, year


async def complete_matching_requests_on_arrival(
    *,
    session: AsyncSession,
    notify_service: NotificationService,
    server_instance: ServerInstance,
    client: MediaService,
    item: ArrivedItem,
) -> None:
    """在 Emby/Jellyfin 真实入库时原子认领已批准求片，单次触发 REQUEST_COMPLETED 并同步审核卡片。"""
    repo = RequestRepository(session)
    if not await repo.has_uncompleted_approved(server_instance.id):
        return

    tmdb_id, tvdb_id, title, year = await _identify(client, item)
    lower_type = item.item_type.strip().lower()
    exact_matches: list[tuple[str, int]] = []
    non_radarr_tmdb_id: int | None = None
    if lower_type == "movie":
        if tmdb_id is not None:
            exact_matches.append(("tmdb", tmdb_id))
    elif lower_type in ("series", "season", "episode"):
        if tvdb_id is not None:
            exact_matches.append(("tvdb", tvdb_id))
        non_radarr_tmdb_id = tmdb_id
    else:
        if tvdb_id is not None:
            exact_matches.append(("tvdb", tvdb_id))
        if tmdb_id is not None:
            exact_matches.append(("tmdb", tmdb_id))

    claimed_requests: list[MediaRequest] = await repo.claim_approved_for_completion(
        media_server_id=server_instance.id,
        exact_matches=exact_matches,
        non_radarr_tmdb_id=non_radarr_tmdb_id,
    )
    if not claimed_requests:
        return

    economy = EffectiveEconomyContext.from_cache(server_instance)
    for req in claimed_requests:
        media_title = req.title or title or str(req.media_id)
        payload = RequestCompletedPayload(
            server_name=client.server_name,
            media_title=media_title,
            library_name=req.library_name,
            media_year=year,
            item_type=item.item_type or None,
            reserved_cost=req.reserved_cost,
            request_id=req.id,
            economy=economy,
        )
        await emit_notification_safely(
            notify_service.app,
            payload,
            user_id=req.user_id,
            server_id=req.media_server_id,
            session=session,
        )
        await notify_request_followers(
            notify_service.app,
            session,
            req,
            replace(payload, reserved_cost=0, is_follower=True),
        )
        await sync_request_topic_card_status(
            notify_service,
            req,
            stage="completed",
            server_name=client.server_name,
            media_title=media_title,
            economy=economy,
            session=session,
            approver_name=req.approver_name,
        )

"""影片入库：补齐通知所需的影片信息，并完成对应的求片。"""

from collections.abc import Mapping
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


def _parse_positive_int(raw: Any) -> int | None:
    """将外部 Provider ID 安全解析为正整数，无效值返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(str(raw).strip())
        return val if val > 0 else None
    except ValueError, TypeError:
        return None


def _extract_provider_ids_from_mapping(
    mapping: Mapping[str, Any] | None, *, jellyfin_extra: bool = False
) -> tuple[int | None, int | None]:
    """大小写不敏感提取 TMDB 与 TVDB 正整数 ID。"""
    if not mapping:
        return None, None
    tmdb_keys = {"provider_tmdb"} if jellyfin_extra else {"tmdb"}
    tvdb_keys = {"provider_tvdb"} if jellyfin_extra else {"tvdb"}
    tmdb_id: int | None = None
    tvdb_id: int | None = None
    for key, value in mapping.items():
        lower_key = str(key).strip().lower()
        if tmdb_id is None and lower_key in tmdb_keys:
            tmdb_id = _parse_positive_int(value)
        elif tvdb_id is None and lower_key in tvdb_keys:
            tvdb_id = _parse_positive_int(value)
    return tmdb_id, tvdb_id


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


def _extract_str_provider_ids(
    mapping: Mapping[str, Any] | None, *, jellyfin_extra: bool = False
) -> tuple[str | None, str | None, str | None]:
    """大小写不敏感提取 TMDB / TVDB / IMDb 字符串标识。"""
    if not mapping:
        return None, None, None
    tmdb_keys = {"provider_tmdb"} if jellyfin_extra else {"tmdb"}
    tvdb_keys = {"provider_tvdb"} if jellyfin_extra else {"tvdb"}
    imdb_keys = {"provider_imdb"} if jellyfin_extra else {"imdb"}
    tmdb_id: str | None = None
    tvdb_id: str | None = None
    imdb_id: str | None = None
    for raw_k, raw_v in mapping.items():
        if raw_v is None:
            continue
        val = str(raw_v).strip()
        if not val:
            continue
        lk = str(raw_k).strip().lower()
        if tmdb_id is None and lk in tmdb_keys:
            tmdb_id = val
        elif tvdb_id is None and lk in tvdb_keys:
            tvdb_id = val
        elif imdb_id is None and lk in imdb_keys:
            imdb_id = val
    return tmdb_id, tvdb_id, imdb_id


async def enrich_library_new_metadata(
    *,
    notify_service: NotificationService,
    event: NotificationEvent,
    server_id: int,
    session: AsyncSession,
    client: MediaService,
    item_id: str,
    item_type: str,
    series_id: str | None,
    initial_run_time_ticks: int | None,
    initial_community_rating: float | None,
    initial_genres: list[str],
    initial_providers: Mapping[str, Any] | None,
    jellyfin_extra: bool,
    initial_critic_rating: float | None = None,
    initial_official_rating: str | None = None,
    initial_media_spec: MediaTechSpec | None = None,
    initial_size_bytes: int | None = None,
) -> dict[str, Any]:
    """仅当目标服务器开启入库通知路由时，非致命补齐片长、评分、分级、音视频规格、外链与海报字节。"""
    tmdb_id, tvdb_id, imdb_id = _extract_str_provider_ids(
        initial_providers, jellyfin_extra=jellyfin_extra
    )
    run_time_ticks = initial_run_time_ticks
    community_rating = initial_community_rating
    critic_rating = initial_critic_rating
    official_rating = initial_official_rating
    genres = list(initial_genres)
    media_spec = initial_media_spec
    size_bytes = initial_size_bytes
    image: bytes | None = None

    def _collect() -> dict[str, Any]:
        return {
            "run_time_ticks": run_time_ticks,
            "community_rating": community_rating,
            "critic_rating": critic_rating,
            "official_rating": official_rating,
            "genres": tuple(genres),
            "media_spec": media_spec,
            "size_bytes": size_bytes,
            "tmdb_id": tmdb_id,
            "tvdb_id": tvdb_id,
            "imdb_id": imdb_id,
            "image": image,
        }

    if not await notify_service.has_route_targets(
        event, server_id=server_id, session=session
    ):
        return _collect()

    def _merge_info(
        info: Any,
        *,
        prefer_providers: bool = False,
        include_runtime: bool = True,
        include_media_spec: bool = True,
    ) -> None:
        nonlocal run_time_ticks, community_rating, critic_rating, official_rating
        nonlocal genres, media_spec, size_bytes, tmdb_id, tvdb_id, imdb_id
        if info is None:
            return
        if include_runtime and run_time_ticks is None:
            rt = getattr(info, "RunTimeTicks", None)
            if isinstance(rt, int) and not isinstance(rt, bool) and rt > 0:
                run_time_ticks = rt
        if community_rating is None:
            cr = getattr(info, "CommunityRating", None)
            if isinstance(cr, (int, float)) and not isinstance(cr, bool) and cr > 0:
                community_rating = float(cr)
        if critic_rating is None:
            ct = getattr(info, "CriticRating", None)
            if isinstance(ct, (int, float)) and not isinstance(ct, bool) and ct > 0:
                critic_rating = float(ct)
        if not official_rating:
            off = getattr(info, "OfficialRating", None)
            if isinstance(off, str) and off.strip():
                official_rating = off.strip()
        if not genres:
            raw_g = getattr(info, "Genres", None)
            if isinstance(raw_g, list):
                genres = [str(g).strip() for g in raw_g if str(g).strip()]
        if include_media_spec and media_spec is None:
            extracted_spec = extract_emby_media_spec(info)
            if extracted_spec is not None:
                media_spec = extracted_spec
        if include_media_spec and size_bytes is None:
            raw_size = getattr(info, "Size", None)
            if (
                isinstance(raw_size, int)
                and not isinstance(raw_size, bool)
                and raw_size > 0
            ):
                size_bytes = raw_size
            else:
                raw_sources = getattr(info, "MediaSources", None)
                if isinstance(raw_sources, list):
                    for src in raw_sources:
                        src_size = getattr(src, "Size", None)
                        if (
                            isinstance(src_size, int)
                            and not isinstance(src_size, bool)
                            and src_size > 0
                        ):
                            size_bytes = src_size
                            break
        prov = getattr(info, "ProviderIds", None)
        if isinstance(prov, Mapping):
            p_tmdb, p_tvdb, p_imdb = _extract_str_provider_ids(prov)
            if prefer_providers:
                tmdb_id = p_tmdb or tmdb_id
                tvdb_id = p_tvdb or tvdb_id
                imdb_id = p_imdb or imdb_id
            else:
                tmdb_id = tmdb_id or p_tmdb
                tvdb_id = tvdb_id or p_tvdb
                imdb_id = imdb_id or p_imdb

    lower_type = item_type.strip().lower()
    is_child_tv = lower_type in ("episode", "season")
    # 剧集单集/季优先回查父级 Series 补齐流派、剧集评分、分级与剧集级外链（片长与音视频规格保留由单集自身提供）
    if is_child_tv and series_id:
        series_info = await _safe_get_item_info(client, str(series_id))
        _merge_info(
            series_info,
            prefer_providers=True,
            include_runtime=False,
            include_media_spec=False,
        )

    need_item_info = (
        run_time_ticks is None
        or community_rating is None
        or not genres
        or media_spec is None
        or (tmdb_id is None and tvdb_id is None and imdb_id is None)
    )
    if need_item_info and item_id:
        item_info = await _safe_get_item_info(client, str(item_id))
        _merge_info(item_info, prefer_providers=False, include_media_spec=True)

    image = await _safe_get_item_image(
        client,
        str(item_id),
        fallback_item_id=str(series_id) if series_id else None,
    )
    return _collect()


@dataclass(frozen=True, slots=True)
class ArrivalMediaContext:
    """入库媒体标识解析上下文，收敛媒体项字段并消除跨函数散装参数。"""

    item_id: str
    item_type: str
    series_id: str | None
    payload_providers: Mapping[str, Any] | None
    jellyfin_extra: bool
    fallback_title: str
    fallback_year: int | None


async def _resolve_arrival_media_identifiers(
    client: Any,
    ctx: ArrivalMediaContext,
) -> tuple[int | None, int | None, str, int | None]:
    """解析入库媒体的 TMDB/TVDB ID；剧集单集与季优先回查父级 Series 防止使用单集 ID。"""
    lower_type = ctx.item_type.strip().lower()
    tmdb_id: int | None = None
    tvdb_id: int | None = None
    title = ctx.fallback_title
    year = ctx.fallback_year

    if lower_type in ("episode", "season") and ctx.series_id:
        series_info = await _safe_get_item_info(client, str(ctx.series_id))
        if series_info is not None:
            tmdb_id, tvdb_id = _extract_provider_ids_from_mapping(
                series_info.ProviderIds
            )
            title = (series_info.Name or "").strip() or title
            year = getattr(series_info, "ProductionYear", None) or year

    if tmdb_id is None and tvdb_id is None:
        tmdb_id, tvdb_id = _extract_provider_ids_from_mapping(
            ctx.payload_providers, jellyfin_extra=ctx.jellyfin_extra
        )

    if tmdb_id is None and tvdb_id is None and ctx.item_id:
        item_info = await _safe_get_item_info(client, str(ctx.item_id))
        if item_info is not None:
            tmdb_id, tvdb_id = _extract_provider_ids_from_mapping(item_info.ProviderIds)

    return tmdb_id, tvdb_id, title, year


async def complete_matching_requests_on_arrival(
    *,
    session: AsyncSession,
    notify_service: NotificationService,
    server_instance: ServerInstance,
    client: MediaService,
    media_ctx: ArrivalMediaContext,
) -> None:
    """在 Emby/Jellyfin 真实入库时原子认领已批准求片，单次触发 REQUEST_COMPLETED 并同步审核卡片。"""
    if not isinstance(session, AsyncSession):
        return
    repo = RequestRepository(session)
    if not await repo.has_uncompleted_approved(server_instance.id):
        return

    tmdb_id, tvdb_id, title, year = await _resolve_arrival_media_identifiers(
        client, media_ctx
    )
    lower_type = media_ctx.item_type.strip().lower()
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
            item_type=media_ctx.item_type or None,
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

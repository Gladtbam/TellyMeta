import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from clients.ai_client import AIClientWarper
from clients.media_service import MediaService
from clients.qb_client import QbittorrentClient
from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from clients.tmdb_client import TmdbClient
from clients.tvdb_client import TvdbClient
from core.config import get_settings
from core.database import get_db
from core.task_utils import create_background_task
from models.emby_webhook import (
    EmbyPayload,
    LibraryDeletedEvent,
    LibraryNewEvent,
    SystemNotificationTestEvent,
    SystemWebhookTestEvent,
    TaskFailedEvent,
    UserAuthenticatedEvent,
    UserAuthenticationFailedEvent,
    UserLockedOutEvent,
)
from models.events import NotificationEvent
from models.jellyfin_webhook import (
    AuthenticationEvent,
    GenericEvent,
    ItemEvent,
    JellyfinPayload,
    NotificationType,
    TaskEvent,
    UserEvent,
)
from models.orm import ServerInstance
from models.radarr_webhook import (
    RadarrPayload,
    RadarrWebhookAddedPayload,
    RadarrWebhookDownloadPayload,
    RadarrWebhookGrabPayload,
    RadarrWebhookMovieDeletePayload,
    RadarrWebhookMovieFileDeletePayload,
    RadarrWebhookRenamePayload,
)
from models.sonarr_webhook import (
    SonarrPayload,
    SonarrWebhookDownloadPayload,
    SonarrWebhookEpisodeDeletePayload,
    SonarrWebhookGrabPayload,
    SonarrWebhookRenamePayload,
    SonarrWebhookSeriesAddPayload,
    SonarrWebhookSeriesDeletePayload,
)
from repositories.config_repo import ConfigRepository
from routes.dependencies import (
    get_ai_client,
    get_media_clients,
    get_notification_service,
    get_qb_clients,
    get_radarr_clients,
    get_server_by_token,
    get_sonarr_clients,
    get_task_queue,
    get_tmdb_client,
    get_tvdb_client,
)
from services.arr_events import (
    emit_arr_common_event,
    finalize_arr_download_ops,
    resolve_mkv_task_target,
)
from services.library_arrival import (
    ArrivalMediaContext,
    complete_matching_requests_on_arrival,
    enrich_library_new_metadata,
)
from services.login_alert_service import LoginAlertService
from services.media_auth_risk import record_media_auth_failure
from services.notification_renderer import (
    EmbyLibraryNewPayload,
    JellyfinLibraryNewPayload,
    MediaLibraryDeletedPayload,
    MediaSubtitleFailedPayload,
    MediaSystemTestPayload,
    MediaTaskFailedPayload,
    MediaUserLockedOutPayload,
    RadarrDeletePayload,
    RadarrDownloadPayload,
    RadarrGrabPayload,
    RadarrMovieAddPayload,
    RadarrRenamePayload,
    SonarrDeletePayload,
    SonarrDownloadPayload,
    SonarrGrabPayload,
    SonarrRenamePayload,
    SonarrSeriesAddPayload,
    extract_emby_media_spec,
    extract_jellyfin_extra_media_spec,
)
from services.notification_service import (
    NotificationService,
    emit_notification_safely,
)
from services.traffic_service import record_traffic_webhook_session
from services.watch_time.events import (
    NormalizedPlaybackEvent,
    normalize_emby_playback_event,
    normalize_jellyfin_playback_event,
)
from services.watch_time_service import WatchTimeService
from workers.mkv_worker import MkvTask
from workers.nfo_worker import (
    create_episode_nfo,
    create_movie_nfo,
    handle_movie_add_metadata,
    handle_series_add_metadata,
)
from workers.translator_worker import (
    add_translate_media_item,
    cancel_translate_media_item,
)

router = APIRouter()


settings = get_settings()


def _get_extra_ci(mapping: Mapping[str, Any] | None, keys: tuple[str, ...]) -> Any:
    """从 Pydantic extra 字段映射中大小写不敏感读取首个非空值。"""
    if not mapping:
        return None
    target_set = {k.lower() for k in keys}
    for k, v in mapping.items():
        if str(k).strip().lower() in target_set and v not in (None, ""):
            return v
    return None


@router.post("/webhook/sonarr", status_code=202)
async def sonarr_webhook(
    payload: SonarrPayload,
    server_instance: ServerInstance = Depends(get_server_by_token),
    sonarr_clients: dict[int, SonarrClient] = Depends(get_sonarr_clients),
    tmdb_client: TmdbClient | None = Depends(get_tmdb_client),
    tvdb_client: TvdbClient | None = Depends(get_tvdb_client),
    task_queue: asyncio.Queue | None = Depends(get_task_queue),
    qb_clients: dict[int, QbittorrentClient] = Depends(get_qb_clients),
    notify_service: NotificationService = Depends(get_notification_service),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """处理来自 Sonarr 的 Webhook"""
    client = sonarr_clients.get(server_instance.id)
    if not client:
        return Response(content="Webhook received (Client Not Found)", status_code=200)

    logger.info(
        "收到来自 {} 的 Webhook, 事件类型: {}", client.server_name, payload.eventType
    )

    if isinstance(payload, SonarrWebhookSeriesAddPayload):
        if mapped_path := client.to_local_path(payload.series.path):
            payload.series.path = mapped_path
        if tmdb_client and getattr(server_instance, "allow_nfo", True):
            create_background_task(
                handle_series_add_metadata(
                    client,
                    payload,
                    tmdb_client,
                    tvdb_client,
                    server_id=server_instance.id,
                )
            )

        await emit_notification_safely(
            notify_service.app,
            SonarrSeriesAddPayload.from_webhook(
                payload, server_name=client.server_name
            ),
            server_id=server_instance.id,
            session=session,
        )
    elif isinstance(payload, SonarrWebhookDownloadPayload):
        unmapped_remote_path: str | None = None
        unmapped_diag: str | None = None
        if payload.episodeFile and payload.episodeFile.path:
            remote_path = payload.episodeFile.path
            should_mkv, mkv_local_path, mkv_diag = resolve_mkv_task_target(
                remote_path, client, server_instance
            )
            if mapped_path := client.to_local_path(remote_path):
                payload.episodeFile.path = mapped_path
            if tmdb_client and getattr(server_instance, "allow_nfo", True):
                create_background_task(
                    create_episode_nfo(
                        payload,
                        tmdb_client,
                        tvdb_client,
                        server_name=client.server_name,
                        server_id=server_instance.id,
                    )
                )
            if task_queue and should_mkv and mkv_local_path:
                await task_queue.put(
                    MkvTask(mkv_local_path, server_instance.id, client.server_name)
                )
            elif mkv_diag:
                logger.warning(mkv_diag)
                unmapped_remote_path = remote_path
                unmapped_diag = mkv_diag

        await emit_notification_safely(
            notify_service.app,
            SonarrDownloadPayload.from_webhook(payload, server_name=client.server_name),
            server_id=server_instance.id,
            session=session,
        )

        await finalize_arr_download_ops(
            server_instance=server_instance,
            server_name=client.server_name,
            download_id=payload.downloadId,
            qb_clients=qb_clients,
            notify_service=notify_service,
            session=session,
            unmapped_remote_path=unmapped_remote_path,
            unmapped_diag=unmapped_diag,
        )
    elif isinstance(payload, SonarrWebhookGrabPayload):
        await emit_notification_safely(
            notify_service.app,
            SonarrGrabPayload.from_webhook(payload, server_name=client.server_name),
            server_id=server_instance.id,
            session=session,
        )
    elif isinstance(payload, SonarrWebhookRenamePayload):
        await emit_notification_safely(
            notify_service.app,
            SonarrRenamePayload.from_webhook(payload, server_name=client.server_name),
            server_id=server_instance.id,
            session=session,
        )
    elif isinstance(
        payload, (SonarrWebhookEpisodeDeletePayload, SonarrWebhookSeriesDeletePayload)
    ):
        await emit_notification_safely(
            notify_service.app,
            SonarrDeletePayload.from_webhook(payload, server_name=client.server_name),
            server_id=server_instance.id,
            session=session,
        )
    else:
        await emit_arr_common_event(
            payload,
            server_instance=server_instance,
            server_name=client.server_name,
            notify_service=notify_service,
            session=session,
        )

    return Response(content="Webhook received", status_code=200)


@router.post("/webhook/radarr", status_code=202)
async def radarrarr_webhook(
    payload: RadarrPayload,
    server_instance: ServerInstance = Depends(get_server_by_token),
    radarr_clients: dict[int, RadarrClient] = Depends(get_radarr_clients),
    tmdb_client: TmdbClient | None = Depends(get_tmdb_client),
    task_queue: asyncio.Queue | None = Depends(get_task_queue),
    qb_clients: dict[int, QbittorrentClient] = Depends(get_qb_clients),
    notify_service: NotificationService = Depends(get_notification_service),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """处理来自 Radarr 的 Webhook"""
    client = radarr_clients.get(server_instance.id)
    if not client:
        return Response(content="Webhook received (Client Not Found)", status_code=200)

    logger.info(
        "收到来自 {} 的 Webhook, 事件类型: {}", client.server_name, payload.eventType
    )

    if isinstance(payload, RadarrWebhookDownloadPayload):
        unmapped_remote_path: str | None = None
        unmapped_diag: str | None = None
        if payload.movieFile and payload.movieFile.path:
            remote_path = payload.movieFile.path
            should_mkv, mkv_local_path, mkv_diag = resolve_mkv_task_target(
                remote_path, client, server_instance
            )
            if mapped_path := client.to_local_path(remote_path):
                payload.movieFile.path = mapped_path
            if task_queue and should_mkv and mkv_local_path:
                await task_queue.put(
                    MkvTask(mkv_local_path, server_instance.id, client.server_name)
                )
            elif mkv_diag:
                logger.warning(mkv_diag)
                unmapped_remote_path = remote_path
                unmapped_diag = mkv_diag

        if getattr(server_instance, "allow_nfo", True) and (
            local_movie_file := payload.movieFile and payload.movieFile.path
        ):
            create_background_task(
                create_movie_nfo(
                    Path(local_movie_file).with_suffix(".nfo"),
                    payload.movie.tmdbId,
                    tmdb_client,
                    server_name=client.server_name,
                    server_id=server_instance.id,
                )
            )

        await emit_notification_safely(
            notify_service.app,
            RadarrDownloadPayload.from_webhook(payload, server_name=client.server_name),
            server_id=server_instance.id,
            session=session,
        )

        await finalize_arr_download_ops(
            server_instance=server_instance,
            server_name=client.server_name,
            download_id=payload.downloadId,
            qb_clients=qb_clients,
            notify_service=notify_service,
            session=session,
            unmapped_remote_path=unmapped_remote_path,
            unmapped_diag=unmapped_diag,
        )
    elif isinstance(payload, RadarrWebhookAddedPayload):
        if local_folder_path := client.to_local_path(payload.movie.folderPath):
            payload.movie.folderPath = local_folder_path
            if getattr(server_instance, "allow_nfo", True):
                create_background_task(
                    handle_movie_add_metadata(
                        payload,
                        tmdb_client,
                        server_name=client.server_name,
                        server_id=server_instance.id,
                    )
                )
        await emit_notification_safely(
            notify_service.app,
            RadarrMovieAddPayload.from_webhook(payload, server_name=client.server_name),
            server_id=server_instance.id,
            session=session,
        )
    elif isinstance(payload, RadarrWebhookGrabPayload):
        await emit_notification_safely(
            notify_service.app,
            RadarrGrabPayload.from_webhook(payload, server_name=client.server_name),
            server_id=server_instance.id,
            session=session,
        )
    elif isinstance(payload, RadarrWebhookRenamePayload):
        await emit_notification_safely(
            notify_service.app,
            RadarrRenamePayload.from_webhook(payload, server_name=client.server_name),
            server_id=server_instance.id,
            session=session,
        )
    elif isinstance(
        payload, (RadarrWebhookMovieFileDeletePayload, RadarrWebhookMovieDeletePayload)
    ):
        await emit_notification_safely(
            notify_service.app,
            RadarrDeletePayload.from_webhook(payload, server_name=client.server_name),
            server_id=server_instance.id,
            session=session,
        )
    else:
        await emit_arr_common_event(
            payload,
            server_instance=server_instance,
            server_name=client.server_name,
            notify_service=notify_service,
            session=session,
        )

    return Response(content="Webhook received", status_code=200)


async def _process_playback_webhook(
    request: Request,
    session: AsyncSession,
    server_instance: ServerInstance,
    playback_event: NormalizedPlaybackEvent | None,
) -> None:
    """统一处理来自 Emby / Jellyfin Webhook 的标准化播放状态事件。

    Args:
        request: FastAPI 请求对象，用于向 ``WatchTimeService`` 传递 ``app`` 以按需挂载 Emby 心跳。
        session: 异步数据库会话。
        server_instance: 当前触发 Webhook 的服务器实例。
        playback_event: 标准化播放事件；非播放类 Webhook 或缺少必需标识时为 ``None``。
    """
    if playback_event is None:
        return
    # 先结束鉴权依赖 get_server_by_token 打开的只读事务，确保加锁后读取最新数据库快照
    if session.in_transaction():
        await session.commit()
    watch_time_service = WatchTimeService(session)
    await watch_time_service.process_playback_event(
        server_instance,
        playback_event,
        app=request.app,
        commit=True,
    )


def _warm_traffic_attribution_cache(
    request: Request,
    server_instance: ServerInstance,
    *,
    media_user_id: str | None,
    device_id: str | None,
    play_session_id: str | None = None,
) -> None:
    """将 Emby/Jellyfin 认证与播放 Webhook 携带的设备/会话映射预热到流量归因缓存

    仅当全局与目标服务器流量采集均启用时才预热归因映射，关闭流量体系时跳过无谓写入。

    Args:
        request: FastAPI 请求对象，用于定位 ``app.state.traffic_service``。
        server_instance: 当前触发 Webhook 的服务器实例。
        media_user_id: 媒体平台侧用户 ID。
        device_id: 客户端设备标识（可为空）。
        play_session_id: 播放会话标识（可为空）。
    """
    if not (
        ConfigRepository.is_traffic_enabled_from_cache()
        and bool(server_instance.enable_traffic)
    ):
        return
    if not media_user_id or (not device_id and not play_session_id):
        return
    record_traffic_webhook_session(
        request.app,
        server_instance.id,
        media_user_id=media_user_id,
        device_id=device_id,
        play_session_id=play_session_id,
    )


def _extract_emby_device_id(payload: EmbyPayload) -> str | None:
    """从 Emby Webhook 载荷的 Session 或 DeviceInfo 中提取设备 ID"""
    session_obj = getattr(payload, "session", None)
    device_obj = getattr(payload, "device_info", None)
    return getattr(session_obj, "device_id", None) or getattr(device_obj, "id", None)


@router.post("/webhook/emby", status_code=202)
async def emby_webhook(
    request: Request,
    payload: EmbyPayload,
    server_instance: ServerInstance = Depends(get_server_by_token),
    session: AsyncSession = Depends(get_db),
    ai_client: AIClientWarper | None = Depends(get_ai_client),
    media_clients: dict[int, MediaService] = Depends(get_media_clients),
    notify_service: NotificationService = Depends(get_notification_service),
) -> Response:
    """处理来自 Emby 的 Webhook"""
    client = media_clients.get(server_instance.id)
    if not client:
        return Response(content="Webhook received (Client Not Found)", status_code=200)

    logger.info(
        "收到来自 {} 的 Webhook, 事件类型: {}", client.server_name, payload.event
    )

    if isinstance(payload, LibraryNewEvent):
        if ai_client and getattr(server_instance, "enable_llm_translate", True):
            await add_translate_media_item(server_instance.id, payload.item.id, days=1)

        enriched = await enrich_library_new_metadata(
            notify_service=notify_service,
            event=NotificationEvent.EMBY_LIBRARY_NEW,
            server_id=server_instance.id,
            session=session,
            client=client,
            item_id=payload.item.id,
            item_type=payload.item.type,
            series_id=payload.item.series_id,
            initial_run_time_ticks=payload.item.run_time_ticks,
            initial_community_rating=payload.item.community_rating,
            initial_critic_rating=payload.item.critic_rating,
            initial_official_rating=payload.item.official_rating,
            initial_genres=list(payload.item.genres),
            initial_media_spec=extract_emby_media_spec(payload.item),
            initial_size_bytes=payload.item.size,
            initial_providers=payload.item.provider_ids,
            jellyfin_extra=False,
        )
        await emit_notification_safely(
            notify_service.app,
            EmbyLibraryNewPayload(
                server_name=client.server_name,
                item=payload.item,
                run_time_ticks=enriched["run_time_ticks"],
                community_rating=enriched["community_rating"],
                critic_rating=enriched["critic_rating"],
                official_rating=enriched["official_rating"],
                genres=enriched["genres"],
                media_spec=enriched["media_spec"],
                size_bytes=enriched["size_bytes"],
                tmdb_id=enriched["tmdb_id"] or payload.item.tmdb_id,
                tvdb_id=enriched["tvdb_id"],
                imdb_id=enriched["imdb_id"],
                server_url=server_instance.display_url,
                item_id=payload.item.id,
                media_server_id=payload.item.server_id,
                image=enriched["image"],
            ),
            server_id=server_instance.id,
            session=session,
        )
        await complete_matching_requests_on_arrival(
            session=session,
            notify_service=notify_service,
            server_instance=server_instance,
            client=client,
            media_ctx=ArrivalMediaContext(
                item_id=payload.item.id,
                item_type=payload.item.type,
                series_id=payload.item.series_id,
                payload_providers=payload.item.provider_ids,
                jellyfin_extra=False,
                fallback_title=payload.item.series_name or payload.item.name,
                fallback_year=payload.item.production_year,
            ),
        )
    elif isinstance(payload, LibraryDeletedEvent):
        if ai_client:
            await cancel_translate_media_item(server_instance.id, payload.item.id)
        await emit_notification_safely(
            notify_service.app,
            MediaLibraryDeletedPayload(
                server_name=client.server_name,
                name=payload.item.name,
                series_name=payload.item.series_name,
                year=payload.item.production_year,
                item_type=payload.item.type,
                item_id=payload.item.id,
                season_number=payload.item.parent_index_number,
                episode_number=payload.item.index_number,
            ),
            server_id=server_instance.id,
            session=session,
        )
    elif isinstance(payload, UserLockedOutEvent):
        status, buttons = await LoginAlertService(request.app, session).for_locked_out(
            server_instance.id, payload.user.id
        )
        await emit_notification_safely(
            notify_service.app,
            MediaUserLockedOutPayload(
                server_name=client.server_name,
                media_user_name=payload.user.name,
                media_user_id=payload.user.id,
                account_status=status,
                buttons=buttons,
            ),
            server_id=server_instance.id,
            source_key=f"media_lockout:{server_instance.id}:{payload.user.id or payload.user.name}",
            session=session,
        )
    elif isinstance(payload, UserAuthenticationFailedEvent):
        dev = payload.device_info
        await record_media_auth_failure(
            request.app,
            server_instance=server_instance,
            server_name=client.server_name,
            username=(dev.last_user_name if dev and dev.last_user_name else ""),
            remote_ip=(dev.ip_address if dev and dev.ip_address else ""),
            client_name=(dev.app_name if dev and dev.app_name else ""),
            device_name=(dev.name if dev and dev.name else ""),
            notify_service=notify_service,
            session=session,
        )
    elif isinstance(payload, TaskFailedEvent):
        await emit_notification_safely(
            notify_service.app,
            MediaTaskFailedPayload(
                server_name=client.server_name,
                task_name=payload.title or "计划任务",
                task_state="Failed",
                error_message=payload.description or "",
            ),
            server_id=server_instance.id,
            source_key=f"media_task_failed:{server_instance.id}:{payload.title or 'task'}",
            session=session,
        )
    elif isinstance(payload, (SystemNotificationTestEvent, SystemWebhookTestEvent)):
        await emit_notification_safely(
            notify_service.app,
            MediaSystemTestPayload(
                server_name=client.server_name,
                server_type=server_instance.server_type,
                title=payload.title or "Emby Webhook 测试通知",
                description=payload.description or "",
            ),
            server_id=server_instance.id,
            session=session,
        )
    elif isinstance(payload, UserAuthenticatedEvent):
        # 登录事件提前预热设备映射，减少后续首片流请求对 /Sessions 的回查
        _warm_traffic_attribution_cache(
            request,
            server_instance,
            media_user_id=payload.user.id,
            device_id=_extract_emby_device_id(payload),
        )
    else:
        playback_event = normalize_emby_playback_event(payload)
        if playback_event is not None:
            # 播放事件同步刷新设备与 PlaySessionId 归因缓存，确保同设备换号及纯 PlaySessionId 分片准确命中
            playback_info = getattr(payload, "playback_info", None)
            _warm_traffic_attribution_cache(
                request,
                server_instance,
                media_user_id=playback_event.media_user_id,
                device_id=_extract_emby_device_id(payload),
                play_session_id=getattr(playback_info, "play_session_id", None),
            )
        await _process_playback_webhook(
            request, session, server_instance, playback_event
        )

    return Response(content="Webhook received", status_code=200)


@router.post("/webhook/jellyfin", status_code=202)
async def jellyfin(
    request: Request,
    payload: JellyfinPayload,
    server_instance: ServerInstance = Depends(get_server_by_token),
    session: AsyncSession = Depends(get_db),
    ai_client: AIClientWarper | None = Depends(get_ai_client),
    media_clients: dict[int, MediaService] = Depends(get_media_clients),
    notify_service: NotificationService = Depends(get_notification_service),
) -> Response:
    """处理来自 Jellyfin 的 Webhook"""
    client = media_clients.get(server_instance.id)
    if not client:
        return Response(content="Webhook received (Client Not Found)", status_code=200)

    logger.info(
        "收到来自 {} 的 Webhook, 事件类型: {}",
        client.server_name,
        payload.notification_type,
    )

    if payload.notification_type == NotificationType.ITEM_ADDED and isinstance(
        payload, ItemEvent
    ):
        if ai_client and getattr(server_instance, "enable_llm_translate", True):
            await add_translate_media_item(server_instance.id, payload.item_id, days=1)

        initial_jf_genres = (
            [g.strip() for g in payload.genres.split(",") if g.strip()]
            if payload.genres
            else []
        )
        enriched = await enrich_library_new_metadata(
            notify_service=notify_service,
            event=NotificationEvent.JELLYFIN_LIBRARY_NEW,
            server_id=server_instance.id,
            session=session,
            client=client,
            item_id=payload.item_id,
            item_type=payload.item_type,
            series_id=payload.series_id,
            initial_run_time_ticks=payload.run_time_ticks,
            initial_community_rating=None,
            initial_genres=initial_jf_genres,
            initial_media_spec=extract_jellyfin_extra_media_spec(payload.model_extra),
            initial_providers=payload.model_extra,
            jellyfin_extra=True,
        )
        await emit_notification_safely(
            notify_service.app,
            JellyfinLibraryNewPayload(
                server_name=client.server_name,
                item=payload,
                run_time_ticks=enriched["run_time_ticks"],
                community_rating=enriched["community_rating"],
                critic_rating=enriched["critic_rating"],
                official_rating=enriched["official_rating"],
                genres=enriched["genres"],
                media_spec=enriched["media_spec"],
                size_bytes=enriched["size_bytes"],
                tmdb_id=enriched["tmdb_id"],
                tvdb_id=enriched["tvdb_id"],
                imdb_id=enriched["imdb_id"],
                server_url=server_instance.display_url or payload.server_url,
                item_id=payload.item_id,
                media_server_id=payload.server_id,
                image=enriched["image"],
            ),
            server_id=server_instance.id,
            session=session,
        )
        await complete_matching_requests_on_arrival(
            session=session,
            notify_service=notify_service,
            server_instance=server_instance,
            client=client,
            media_ctx=ArrivalMediaContext(
                item_id=payload.item_id,
                item_type=payload.item_type,
                series_id=payload.series_id,
                payload_providers=payload.model_extra,
                jellyfin_extra=True,
                fallback_title=payload.series_name or payload.name,
                fallback_year=payload.year,
            ),
        )
    elif payload.notification_type == NotificationType.ITEM_DELETED and isinstance(
        payload, ItemEvent
    ):
        if ai_client:
            await cancel_translate_media_item(server_instance.id, payload.item_id)
        await emit_notification_safely(
            notify_service.app,
            MediaLibraryDeletedPayload(
                server_name=client.server_name,
                name=payload.name,
                series_name=payload.series_name,
                year=payload.year,
                item_type=payload.item_type,
                item_id=payload.item_id,
                season_number=payload.season_number,
                episode_number=payload.episode_number,
            ),
            server_id=server_instance.id,
            session=session,
        )
    elif (
        payload.notification_type == NotificationType.SUBTITLE_DOWNLOAD_FAILURE
        and isinstance(payload, ItemEvent)
    ):
        extra = payload.model_extra or {}
        language = str(
            _get_extra_ci(extra, ("language", "subtitlelanguage", "subtitle_language"))
            or ""
        )
        err_msg = str(
            _get_extra_ci(extra, ("errormessage", "error_message", "message", "error"))
            or ""
        )
        await emit_notification_safely(
            notify_service.app,
            MediaSubtitleFailedPayload(
                server_name=client.server_name,
                item_name=payload.name,
                series_name=payload.series_name,
                item_type=payload.item_type,
                language=language,
                error_message=err_msg,
            ),
            server_id=server_instance.id,
            source_key=f"media_sub_failed:{server_instance.id}:{payload.item_id}",
            session=session,
        )
    elif payload.notification_type == NotificationType.USER_LOCKED_OUT and isinstance(
        payload, UserEvent
    ):
        status, buttons = await LoginAlertService(request.app, session).for_locked_out(
            server_instance.id, payload.user_id
        )
        await emit_notification_safely(
            notify_service.app,
            MediaUserLockedOutPayload(
                server_name=client.server_name,
                media_user_name=payload.notification_username or payload.user_id,
                media_user_id=payload.user_id,
                account_status=status,
                buttons=buttons,
            ),
            server_id=server_instance.id,
            source_key=f"media_lockout:{server_instance.id}:{payload.user_id or payload.notification_username}",
            session=session,
        )
    elif (
        isinstance(payload, AuthenticationEvent)
        and payload.notification_type == NotificationType.AUTHENTICATION_FAILURE
    ):
        await record_media_auth_failure(
            request.app,
            server_instance=server_instance,
            server_name=client.server_name,
            username=payload.username or payload.notification_username or "",
            remote_ip=payload.remote_end_point or "",
            client_name=payload.app
            or payload.client_name
            or payload.client_name_pb
            or "",
            device_name=payload.device_name or "",
            notify_service=notify_service,
            session=session,
        )
    elif (
        isinstance(payload, TaskEvent)
        and payload.notification_type == NotificationType.TASK_COMPLETED
    ):
        task_state_l = (payload.task_state or "").strip().lower()
        result_status_l = (payload.result_status or "").strip().lower()
        if "fail" in task_state_l or "fail" in result_status_l:
            await emit_notification_safely(
                notify_service.app,
                MediaTaskFailedPayload(
                    server_name=client.server_name,
                    task_name=payload.task_name,
                    task_state=payload.task_state,
                    error_message=(
                        payload.result_error_message
                        or payload.result_long_error_message
                        or ""
                    ),
                ),
                server_id=server_instance.id,
                source_key=f"media_task_failed:{server_instance.id}:{payload.task_id or payload.task_name}",
                session=session,
            )
    elif (
        isinstance(payload, GenericEvent)
        and payload.notification_type == NotificationType.GENERIC
    ):
        await emit_notification_safely(
            notify_service.app,
            MediaSystemTestPayload(
                server_name=client.server_name,
                server_type=server_instance.server_type,
                title=payload.name or "Jellyfin Webhook 测试通知",
                description=payload.description or "",
            ),
            server_id=server_instance.id,
            session=session,
        )
    elif isinstance(payload, AuthenticationEvent) and payload.notification_type in (
        NotificationType.AUTHENTICATION_SUCCESS,
        NotificationType.SESSION_START,
    ):
        # 认证或会话启动事件提前预热设备映射，减少后续首片流请求对 /Sessions 的回查
        _warm_traffic_attribution_cache(
            request,
            server_instance,
            media_user_id=payload.user_id,
            device_id=payload.device_id,
        )
    else:
        playback_event = normalize_jellyfin_playback_event(payload)
        if playback_event is not None:
            # 播放事件同步刷新设备与 PlaySessionId 归因缓存，确保同设备换号及纯 PlaySessionId 分片准确命中
            _warm_traffic_attribution_cache(
                request,
                server_instance,
                media_user_id=playback_event.media_user_id,
                device_id=getattr(payload, "device_id", None),
                play_session_id=(
                    getattr(payload, "play_session_id", None)
                    or getattr(payload, "PlaySessionId", None)
                ),
            )
        await _process_playback_webhook(
            request, session, server_instance, playback_event
        )
    return Response(content="Webhook received", status_code=200)

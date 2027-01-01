import asyncio
from functools import partial
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from clients.media_service import MediaService
from clients.qb_client import QbittorrentClient
from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from clients.tmdb_client import TmdbClient
from clients.tvdb_client import TvdbClient
from core.config import get_settings
from core.database import get_db
from core.task_utils import create_background_task
from models.emby_webhook import EmbyPayload
from models.jellyfin_webhook import JellyfinPayload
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
from routes.dependencies import (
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
from services.notification_renderer import (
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
)
from services.notification_service import (
    NotificationService,
    emit_notification_safely,
)
from workers.media_events import MediaServerEvents
from workers.mkv_worker import MkvTask
from workers.nfo_worker import (
    create_episode_nfo,
    create_movie_nfo,
    handle_movie_add_metadata,
    handle_series_add_metadata,
)

router = APIRouter()


settings = get_settings()


def get_media_server_events(
    request: Request,
    server: ServerInstance = Depends(get_server_by_token),
    media_clients: dict[int, MediaService] = Depends(get_media_clients),
    session: AsyncSession = Depends(get_db),
) -> MediaServerEvents | None:
    """返回发来事件的媒体服务器的处理器；服务器已停用时为 ``None``。"""
    client = media_clients.get(server.id)
    return MediaServerEvents(request.app, session, server, client) if client else None


# 只需要转换为通知并发送的事件
_SONARR_NOTICES: dict[type, Any] = {
    SonarrWebhookGrabPayload: SonarrGrabPayload,
    SonarrWebhookRenamePayload: SonarrRenamePayload,
    SonarrWebhookEpisodeDeletePayload: SonarrDeletePayload,
    SonarrWebhookSeriesDeletePayload: SonarrDeletePayload,
}
_RADARR_NOTICES: dict[type, Any] = {
    RadarrWebhookGrabPayload: RadarrGrabPayload,
    RadarrWebhookRenamePayload: RadarrRenamePayload,
    RadarrWebhookMovieFileDeletePayload: RadarrDeletePayload,
    RadarrWebhookMovieDeletePayload: RadarrDeletePayload,
}


async def _localize_media_file(
    media_file: Any,
    client: SonarrClient | RadarrClient,
    server: ServerInstance,
    task_queue: asyncio.Queue | None,
) -> tuple[str | None, str | None]:
    """把下载好的文件改为本机路径，并按设置加入 MKV 清理队列。

    Returns:
        需要清理但找不到本机文件时，返回原路径与原因，供提醒管理员检查路径映射。
    """
    if not media_file or not media_file.path:
        return None, None
    remote_path = media_file.path
    is_needed, local_path, problem = resolve_mkv_task_target(
        remote_path, client, server
    )
    if mapped_path := client.to_local_path(remote_path):
        media_file.path = mapped_path
    if task_queue and is_needed and local_path:
        await task_queue.put(MkvTask(local_path, server.id, client.server_name))
    elif problem:
        logger.warning(problem)
        return remote_path, problem
    return None, None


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

    notify = partial(
        emit_notification_safely,
        notify_service.app,
        server_id=server_instance.id,
        session=session,
    )

    if isinstance(payload, SonarrWebhookSeriesAddPayload):
        if mapped_path := client.to_local_path(payload.series.path):
            payload.series.path = mapped_path
        if tmdb_client and server_instance.allow_nfo:
            create_background_task(
                handle_series_add_metadata(
                    client,
                    payload,
                    tmdb_client,
                    tvdb_client,
                    server_id=server_instance.id,
                )
            )

        await notify(
            SonarrSeriesAddPayload.from_webhook(payload, server_name=client.server_name)
        )
    elif isinstance(payload, SonarrWebhookDownloadPayload):
        unmapped_path, unmapped_diag = await _localize_media_file(
            payload.episodeFile, client, server_instance, task_queue
        )
        has_file = payload.episodeFile and payload.episodeFile.path
        if has_file and tmdb_client and server_instance.allow_nfo:
            create_background_task(
                create_episode_nfo(
                    payload,
                    tmdb_client,
                    tvdb_client,
                    server_name=client.server_name,
                    server_id=server_instance.id,
                )
            )
        await notify(
            SonarrDownloadPayload.from_webhook(payload, server_name=client.server_name)
        )
        await finalize_arr_download_ops(
            server_instance=server_instance,
            server_name=client.server_name,
            download_id=payload.downloadId,
            qb_clients=qb_clients,
            notify_service=notify_service,
            session=session,
            unmapped_remote_path=unmapped_path,
            unmapped_diag=unmapped_diag,
        )
    elif renderer := _SONARR_NOTICES.get(type(payload)):
        await notify(renderer.from_webhook(payload, server_name=client.server_name))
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

    notify = partial(
        emit_notification_safely,
        notify_service.app,
        server_id=server_instance.id,
        session=session,
    )

    if isinstance(payload, RadarrWebhookDownloadPayload):
        unmapped_path, unmapped_diag = await _localize_media_file(
            payload.movieFile, client, server_instance, task_queue
        )
        movie_file = payload.movieFile and payload.movieFile.path
        if movie_file and server_instance.allow_nfo:
            create_background_task(
                create_movie_nfo(
                    Path(movie_file).with_suffix(".nfo"),
                    payload.movie.tmdbId,
                    tmdb_client,
                    server_name=client.server_name,
                    server_id=server_instance.id,
                )
            )
        await notify(
            RadarrDownloadPayload.from_webhook(payload, server_name=client.server_name)
        )
        await finalize_arr_download_ops(
            server_instance=server_instance,
            server_name=client.server_name,
            download_id=payload.downloadId,
            qb_clients=qb_clients,
            notify_service=notify_service,
            session=session,
            unmapped_remote_path=unmapped_path,
            unmapped_diag=unmapped_diag,
        )
    elif isinstance(payload, RadarrWebhookAddedPayload):
        if local_folder_path := client.to_local_path(payload.movie.folderPath):
            payload.movie.folderPath = local_folder_path
            if server_instance.allow_nfo:
                create_background_task(
                    handle_movie_add_metadata(
                        payload,
                        tmdb_client,
                        server_name=client.server_name,
                        server_id=server_instance.id,
                    )
                )
        await notify(
            RadarrMovieAddPayload.from_webhook(payload, server_name=client.server_name)
        )
    elif renderer := _RADARR_NOTICES.get(type(payload)):
        await notify(renderer.from_webhook(payload, server_name=client.server_name))
    else:
        await emit_arr_common_event(
            payload,
            server_instance=server_instance,
            server_name=client.server_name,
            notify_service=notify_service,
            session=session,
        )

    return Response(content="Webhook received", status_code=200)


@router.post("/webhook/emby", status_code=202)
async def emby_webhook(
    payload: EmbyPayload,
    events: MediaServerEvents | None = Depends(get_media_server_events),
) -> Response:
    """处理来自 Emby 的 Webhook"""
    if events is None:
        return Response(content="Webhook received (Client Not Found)", status_code=200)
    logger.debug(
        "收到来自 {} 的 Webhook, 事件类型: {}", events.server_name, payload.event
    )
    await events.handle_emby(payload)
    return Response(content="Webhook received", status_code=200)


@router.post("/webhook/jellyfin", status_code=202)
async def jellyfin_webhook(
    payload: JellyfinPayload,
    events: MediaServerEvents | None = Depends(get_media_server_events),
) -> Response:
    """处理来自 Jellyfin 的 Webhook"""
    if events is None:
        return Response(content="Webhook received (Client Not Found)", status_code=200)
    logger.debug(
        "收到来自 {} 的 Webhook, 事件类型: {}",
        events.server_name,
        payload.notification_type,
    )
    await events.handle_jellyfin(payload)
    return Response(content="Webhook received", status_code=200)

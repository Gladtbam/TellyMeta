"""Sonarr 与 Radarr 事件的后续处理：告警、MKV 清理判断与做种限制。"""

from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from clients.qb_client import QbittorrentClient
from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from core.task_utils import create_background_task
from models.orm import ServerInstance
from models.radarr_webhook import (
    RadarrWebhookHealthPayload,
    RadarrWebhookManualInteractionPayload,
    RadarrWebhookTestPayload,
)
from models.sonarr_webhook import (
    SonarrWebhookHealthPayload,
    SonarrWebhookManualInteractionPayload,
    SonarrWebhookTestPayload,
)
from repositories.config_repo import ConfigRepository
from repositories.server_repo import ServerRepository
from services.notification_renderer import (
    ArrHealthIssuePayload,
    ArrHealthRestoredPayload,
    ArrManualInteractionPayload,
    ArrTestPayload,
    MkvPathUnmappedPayload,
    QbShareLimitFailedPayload,
)
from services.notification_service import (
    NotificationService,
    emit_notification_safely,
)


async def emit_arr_common_event(
    payload: Any,
    *,
    server_instance: ServerInstance,
    server_name: str,
    notify_service: NotificationService,
    session: AsyncSession,
) -> bool:
    """统一处理 Sonarr / Radarr 共用的运维告警与测试事件（人工干预/健康检查/测试）。"""
    if isinstance(
        payload,
        (SonarrWebhookManualInteractionPayload, RadarrWebhookManualInteractionPayload),
    ):
        dl_title = payload.downloadInfo.title if payload.downloadInfo else ""
        dedupe_part = payload.downloadId or dl_title or "manual"
        await emit_notification_safely(
            notify_service.app,
            ArrManualInteractionPayload.from_webhook(payload, server_name=server_name),
            server_id=server_instance.id,
            source_key=f"arr_manual:{server_instance.id}:{dedupe_part}",
            session=session,
        )
        return True

    if isinstance(payload, (SonarrWebhookHealthPayload, RadarrWebhookHealthPayload)):
        health_source = f"arr_health:{server_instance.id}:{payload.type}"
        if payload.eventType == "Health":
            if (payload.level or "").strip().lower() != "ok":
                await emit_notification_safely(
                    notify_service.app,
                    ArrHealthIssuePayload.from_webhook(
                        payload, server_name=server_name
                    ),
                    server_id=server_instance.id,
                    source_key=health_source,
                    session=session,
                )
        elif payload.eventType == "HealthRestored":
            await emit_notification_safely(
                notify_service.app,
                ArrHealthRestoredPayload.from_webhook(payload, server_name=server_name),
                server_id=server_instance.id,
                source_key=health_source,
                session=session,
            )
        return True

    if isinstance(payload, (SonarrWebhookTestPayload, RadarrWebhookTestPayload)):
        await emit_notification_safely(
            notify_service.app,
            ArrTestPayload.from_webhook(payload, server_name=server_name),
            server_id=server_instance.id,
            session=session,
        )
        return True

    return False


def resolve_mkv_task_target(
    remote_path: str,
    client: SonarrClient | RadarrClient,
    server_instance: ServerInstance | None = None,
) -> tuple[bool, Path | None, str | None]:
    """根据全局配置、服务器级 MKV 开关、排除关键词与路径映射判断是否应入队 MKV 清理。

    Args:
        remote_path: Sonarr/Radarr Webhook 上报的远端媒体文件路径。
        client: 对应的 Arr 客户端实例（用于执行路径映射）。
        server_instance: 可选来源服务器实例，用于校验服务器级 ``enable_mkv_process`` 开关。

    Returns:
        ``(是否入队, 本地路径, 诊断信息)`` 三元组；全局或单服关闭时返回 ``(False, None, None)``。
    """
    if (
        ConfigRepository.cache.get(ConfigRepository.KEY_ENABLE_MKV_PROCESS, "true")
        != "true"
    ):
        return False, None, None
    if server_instance is not None and not bool(
        getattr(server_instance, "enable_mkv_process", True)
    ):
        return False, None, None
    if Path(remote_path).suffix.lower() != ".mkv":
        # 输出为 MKV 格式，替换其他格式的文件会使扩展名与内容不符
        return False, None, None

    exclude_keywords = ConfigRepository.parse_exclude_keywords(
        ConfigRepository.cache.get(ConfigRepository.KEY_MKV_EXCLUDE_KEYWORDS, "")
    )
    if any(kw in remote_path for kw in exclude_keywords):
        return False, None, None

    mapped_path = client.map_remote_path(remote_path)
    if client.path_mappings and not mapped_path and not Path(remote_path).exists():
        return (
            False,
            None,
            f"MKV 路径映射失败（未匹配任何本地映射规则，且本机不存在同名路径）: {remote_path}",
        )

    local_path = mapped_path or remote_path
    if any(kw in local_path for kw in exclude_keywords):
        return False, None, None

    return True, Path(local_path), None


async def _emit_mkv_unmapped_alert(
    *,
    notify_service: NotificationService,
    server_id: int | None,
    server_name: str,
    remote_path: str,
    diagnostic: str,
    session: AsyncSession | None = None,
) -> None:
    """发射 MKV 路径未映射跳过处理运维告警。"""
    try:
        await emit_notification_safely(
            notify_service.app,
            MkvPathUnmappedPayload(
                server_name=server_name,
                remote_path=remote_path,
                diagnostic=diagnostic,
            ),
            server_id=server_id,
            source_key=f"mkv_unmapped:{server_id}:{remote_path}",
            session=session,
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("发射 MKV 路径映射告警失败: {}", exc)


async def _run_qb_share_limit(
    *,
    qb_client: QbittorrentClient,
    torrent_hash: str,
    seeding_time_limit: int,
    arr_server_id: int,
    arr_server_name: str,
    qb_server_id: int,
    qb_server_name: str,
    notify_service: NotificationService,
) -> None:
    """后台设置 qBittorrent 做种分享限制，失败时记录日志并向运维告警通道发射异常事件。"""
    try:
        await qb_client.torrents_set_share_limits(
            torrent_hash=torrent_hash,
            seeding_time_limit=seeding_time_limit,
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error(
            "设置 qBittorrent 做种限制失败: arr={}, qb={}, hash={}, err={}",
            arr_server_name,
            qb_server_name,
            torrent_hash,
            exc,
        )
        # 后台任务独立运行于请求会话之外，不传入已结束的 request session；路由归属目标 qB 实例
        await emit_notification_safely(
            notify_service.app,
            QbShareLimitFailedPayload(
                server_name=arr_server_name,
                qb_server_name=qb_server_name,
                download_id=torrent_hash,
                error_message=str(exc) or type(exc).__name__,
            ),
            server_id=qb_server_id,
            source_key=f"qb_share_limit:{qb_server_id}",
        )


async def finalize_arr_download_ops(
    *,
    server_instance: ServerInstance,
    server_name: str,
    download_id: str | None,
    qb_clients: dict[int, QbittorrentClient],
    notify_service: NotificationService,
    session: AsyncSession,
    unmapped_remote_path: str | None,
    unmapped_diag: str | None,
) -> None:
    """完成 Arr 下载事件的 qB 参数查询、MKV 未映射告警与只读事务收口后再拉起后台 qB 任务。"""
    qb_task_coro = None
    if download_id and server_instance.qb_server_id:
        qb_client = qb_clients.get(server_instance.qb_server_id)
        if qb_client:
            qb_server = await ServerRepository(session).get_by_id(
                server_instance.qb_server_id
            )
            seeding_limit = qb_server.qb_torrent_limit if qb_server else 43200
            qb_server_name = (
                qb_server.name if qb_server else f"qB-{server_instance.qb_server_id}"
            )
            arr_server_name = (
                getattr(server_instance, "name", "") or f"Arr-{server_instance.id}"
            )
            qb_task_coro = _run_qb_share_limit(
                qb_client=qb_client,
                torrent_hash=download_id,
                seeding_time_limit=seeding_limit,
                arr_server_id=int(server_instance.id),
                arr_server_name=arr_server_name,
                qb_server_id=int(server_instance.qb_server_id),
                qb_server_name=qb_server_name,
                notify_service=notify_service,
            )

    if unmapped_diag and unmapped_remote_path is not None:
        await _emit_mkv_unmapped_alert(
            notify_service=notify_service,
            server_id=getattr(server_instance, "id", None),
            server_name=server_name,
            remote_path=unmapped_remote_path,
            diagnostic=unmapped_diag,
            session=session,
        )

    # 在拉起后台协程与请求收尾前关闭只读事务快照，避免 session.close() 回滚与后台日志写入竞争内存连接池
    if (
        isinstance(session, AsyncSession)
        and session.in_transaction()
        and not (session.new or session.dirty or session.deleted)
    ):
        await session.rollback()

    if qb_task_coro is not None:
        create_background_task(qb_task_coro)

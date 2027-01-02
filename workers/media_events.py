"""处理 Emby 与 Jellyfin 通过 Webhook 发来的事件。

两种服务器的字段名称不同，先在 ``handle_emby`` 与 ``handle_jellyfin`` 中整理成相同的内容，
之后的处理只有一份。
"""

from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from clients.media_service import MediaService
from models.emby_webhook import (
    DeviceInfo,
    EmbyPayload,
    LibraryDeletedEvent,
    LibraryNewEvent,
    NotificationSessionInfo,
    SystemNotificationTestEvent,
    SystemWebhookTestEvent,
    TaskFailedEvent,
    UserAuthenticatedEvent,
    UserAuthenticationFailedEvent,
    UserLockedOutEvent,
)
from models.jellyfin_webhook import (
    AuthenticationEvent,
    GenericEvent,
    ItemEvent,
    JellyfinPayload,
    NotificationType,
    PlaybackEvent,
    TaskEvent,
    UserEvent,
)
from models.orm import ServerInstance
from repositories.config_repo import ConfigRepository
from services.alt_accounts import get_alt_account_watch
from services.library_arrival import (
    ArrivedItem,
    collect_library_details,
    complete_matching_requests_on_arrival,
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
from workers.translator_worker import (
    add_translate_media_item,
    cancel_translate_media_item,
)


def _first_extra(extra: Mapping[str, Any], *names: str) -> str:
    """从模板可自行增减的附加字段中，取第一个有内容的，不区分大小写。"""
    return next(
        (
            str(value)
            for key, value in extra.items()
            if key.strip().lower() in names and value not in (None, "")
        ),
        "",
    )


class MediaServerEvents:
    """处理一台 Emby 或 Jellyfin 服务器发来的事件。"""

    def __init__(
        self,
        app: FastAPI,
        session: AsyncSession,
        server: ServerInstance,
        client: MediaService,
    ) -> None:
        self.app = app
        self.session = session
        self.server = server
        self.client = client
        self.server_name = client.server_name
        self.notify_service = NotificationService(app)

    async def handle_emby(self, payload: EmbyPayload) -> None:
        """处理 Emby 的事件。"""
        match payload:
            case LibraryNewEvent(item=item):
                await self._add_item(
                    ArrivedItem(
                        item_id=item.id,
                        item_type=item.type,
                        title=item.series_name or item.name,
                        year=item.production_year,
                        series_id=item.series_id,
                        provider_ids=item.provider_ids,
                        run_time_ticks=item.run_time_ticks,
                        community_rating=item.community_rating,
                        critic_rating=item.critic_rating,
                        official_rating=item.official_rating,
                        genres=item.genres,
                        media_spec=extract_emby_media_spec(item),
                        size_bytes=item.size,
                    ),
                    EmbyLibraryNewPayload,
                    source=item,
                    media_server_id=item.server_id,
                    server_url=self.server.display_url,
                )
            case LibraryDeletedEvent(item=item):
                await self._remove_item(
                    item_id=item.id,
                    item_type=item.type,
                    name=item.name,
                    series_name=item.series_name,
                    year=item.production_year,
                    season_number=item.parent_index_number,
                    episode_number=item.index_number,
                )
            case UserLockedOutEvent(user=user):
                await self._report_locked_out(user.id, user.name)
            case UserAuthenticationFailedEvent(device_info=device):
                await self._report_login_failure(
                    username=device and device.last_user_name,
                    remote_ip=device and device.ip_address,
                    client_name=device and device.app_name,
                    device_name=device and device.name,
                )
            case TaskFailedEvent():
                await self._report_failed_task(
                    name=payload.title or "计划任务",
                    state="Failed",
                    error=payload.description,
                    key=payload.title or "task",
                )
            case SystemNotificationTestEvent() | SystemWebhookTestEvent():
                await self._confirm_test(
                    payload.title or "Emby Webhook 测试通知", payload.description
                )
            case UserAuthenticatedEvent(user=user, session=session, device_info=device):
                self._remember_device(
                    user.id,
                    (session and session.device_id) or (device and device.id),
                )
                self._watch_emby_device(user.id, session, device)
            case _:
                event = normalize_emby_playback_event(payload)
                if event is None:
                    return
                session = getattr(payload, "session", None)
                device = getattr(payload, "device_info", None)
                playback = getattr(payload, "playback_info", None)
                self._watch_emby_device(event.media_user_id, session, device)
                await self._track_playback(
                    event,
                    device_id=(session and session.device_id) or (device and device.id),
                    play_session_id=playback and playback.play_session_id,
                )

    async def handle_jellyfin(self, payload: JellyfinPayload) -> None:
        """处理 Jellyfin 的事件。"""
        kind = payload.notification_type
        extra = payload.model_extra or {}
        match payload:
            case ItemEvent() if kind == NotificationType.ITEM_ADDED:
                await self._add_item(
                    ArrivedItem(
                        item_id=payload.item_id,
                        item_type=payload.item_type,
                        title=payload.series_name or payload.name,
                        year=payload.year,
                        series_id=payload.series_id,
                        provider_ids={
                            key.strip().lower().removeprefix("provider_"): value
                            for key, value in extra.items()
                            if key.strip().lower().startswith("provider_")
                        },
                        run_time_ticks=payload.run_time_ticks,
                        genres=[
                            genre.strip()
                            for genre in (payload.genres or "").split(",")
                            if genre.strip()
                        ],
                        media_spec=extract_jellyfin_extra_media_spec(extra),
                    ),
                    JellyfinLibraryNewPayload,
                    source=payload,
                    media_server_id=payload.server_id,
                    server_url=self.server.display_url or payload.server_url,
                )
            case ItemEvent() if kind == NotificationType.ITEM_DELETED:
                await self._remove_item(
                    item_id=payload.item_id,
                    item_type=payload.item_type,
                    name=payload.name,
                    series_name=payload.series_name,
                    year=payload.year,
                    season_number=payload.season_number,
                    episode_number=payload.episode_number,
                )
            case ItemEvent():
                await self._emit(
                    MediaSubtitleFailedPayload(
                        server_name=self.server_name,
                        item_name=payload.name,
                        series_name=payload.series_name,
                        item_type=payload.item_type,
                        language=_first_extra(
                            extra, "language", "subtitlelanguage", "subtitle_language"
                        ),
                        error_message=_first_extra(
                            extra, "errormessage", "error_message", "message", "error"
                        ),
                    ),
                    source_key=f"media_sub_failed:{self.server.id}:{payload.item_id}",
                )
            case UserEvent() if kind == NotificationType.USER_LOCKED_OUT:
                await self._report_locked_out(
                    payload.user_id, payload.notification_username or payload.user_id
                )
            case AuthenticationEvent() if (
                kind == NotificationType.AUTHENTICATION_FAILURE
            ):
                await self._report_login_failure(
                    username=payload.username or payload.notification_username,
                    remote_ip=payload.remote_end_point,
                    client_name=payload.app
                    or payload.client_name
                    or payload.client_name_pb,
                    device_name=payload.device_name,
                )
            case AuthenticationEvent():
                self._remember_device(payload.user_id, payload.device_id)
                self._watch_jellyfin_device(payload)
            case TaskEvent():
                outcome = f"{payload.task_state} {payload.result_status or ''}"
                if "fail" in outcome.lower():
                    await self._report_failed_task(
                        name=payload.task_name,
                        state=payload.task_state,
                        error=payload.result_error_message
                        or payload.result_long_error_message,
                        key=payload.task_id or payload.task_name,
                    )
            case GenericEvent():
                await self._confirm_test(
                    payload.name or "Jellyfin Webhook 测试通知", payload.description
                )
            case PlaybackEvent():
                self._watch_jellyfin_device(payload)
                await self._track_playback(
                    normalize_jellyfin_playback_event(payload),
                    device_id=payload.device_id,
                    play_session_id=extra.get("play_session_id")
                    or extra.get("PlaySessionId"),
                )

    async def _emit(self, payload: Any, **options: Any) -> None:
        await emit_notification_safely(
            self.app,
            payload,
            server_id=self.server.id,
            session=self.session,
            **options,
        )

    async def _add_item(
        self,
        item: ArrivedItem,
        payload_type: type[EmbyLibraryNewPayload | JellyfinLibraryNewPayload],
        *,
        source: Any,
        media_server_id: str | None,
        server_url: str | None,
    ) -> None:
        """影片入库：安排翻译、发送入库通知，并完成对应的求片。"""
        if self.app.state.ai_client and self.server.enable_llm_translate:
            await add_translate_media_item(self.server.id, item.item_id, days=1)
        details = await collect_library_details(
            self.notify_service,
            self.session,
            self.client,
            item,
            event=payload_type.event,
            server_id=self.server.id,
        )
        await self._emit(
            payload_type(
                server_name=self.server_name,
                item=source,
                item_id=item.item_id,
                media_server_id=media_server_id,
                server_url=server_url,
                **vars(details),
            )
        )
        await complete_matching_requests_on_arrival(
            session=self.session,
            notify_service=self.notify_service,
            server_instance=self.server,
            client=self.client,
            item=item,
        )

    async def _remove_item(self, *, item_id: str, **details: Any) -> None:
        if self.app.state.ai_client:
            await cancel_translate_media_item(self.server.id, item_id)
        await self._emit(
            MediaLibraryDeletedPayload(
                server_name=self.server_name, item_id=item_id, **details
            )
        )

    async def _report_locked_out(self, media_user_id: str, username: str) -> None:
        await LoginAlertService(self.app, self.session).report_locked_out(
            self.server, self.server_name, media_user_id, username
        )

    async def _report_login_failure(
        self,
        *,
        username: str | None,
        remote_ip: str | None,
        client_name: str | None,
        device_name: str | None,
    ) -> None:
        await record_media_auth_failure(
            self.app,
            server_instance=self.server,
            server_name=self.server_name,
            username=username or "",
            remote_ip=remote_ip or "",
            client_name=client_name or "",
            device_name=device_name or "",
            notify_service=self.notify_service,
            session=self.session,
        )

    async def _report_failed_task(
        self, *, name: str, state: str, error: str | None, key: str
    ) -> None:
        await self._emit(
            MediaTaskFailedPayload(
                server_name=self.server_name,
                task_name=name,
                task_state=state,
                error_message=error or "",
            ),
            source_key=f"media_task_failed:{self.server.id}:{key}",
        )

    async def _confirm_test(self, title: str, description: str | None) -> None:
        await self._emit(
            MediaSystemTestPayload(
                server_name=self.server_name,
                server_type=self.server.server_type,
                title=title,
                description=description or "",
            )
        )

    def _remember_device(
        self,
        media_user_id: str,
        device_id: str | None,
        play_session_id: str | None = None,
    ) -> None:
        """记下设备与播放会话属于谁，之后的流量才能直接算到对应的账号。"""
        if (
            ConfigRepository.is_traffic_enabled()
            and self.server.enable_traffic
            and media_user_id
            and (device_id or play_session_id)
        ):
            record_traffic_webhook_session(
                self.app,
                self.server.id,
                media_user_id=media_user_id,
                device_id=device_id,
                play_session_id=play_session_id,
            )

    def _watch_emby_device(
        self,
        media_user_id: str,
        session: NotificationSessionInfo | None,
        device: DeviceInfo | None,
    ) -> None:
        # DeviceInfo.Id 是服务器内部的编号，不同服务器上会重复，不能用来认设备
        get_alt_account_watch(self.app).note_device(
            self.server.id,
            media_user_id,
            (session and session.device_id) or (device and device.reported_device_id),
            device_name=(session and session.device_name) or (device and device.name),
            client_name=(session and session.client) or (device and device.app_name),
        )

    def _watch_jellyfin_device(
        self, payload: AuthenticationEvent | PlaybackEvent
    ) -> None:
        get_alt_account_watch(self.app).note_device(
            self.server.id,
            payload.user_id,
            payload.device_id,
            device_name=payload.device_name,
            client_name=payload.client_name or payload.client_name_pb,
        )

    async def _track_playback(
        self,
        event: NormalizedPlaybackEvent | None,
        *,
        device_id: str | None,
        play_session_id: str | None,
    ) -> None:
        """计算观看时长；缺少用户或影片标识的事件会被忽略。"""
        if event is None:
            return
        # 同一设备可能换了账号，因此每次播放都要更新
        self._remember_device(event.media_user_id, device_id, play_session_id)
        # 验证 Webhook 时已读过数据库，先结束该事务，加锁后才能读到最新数据
        if self.session.in_transaction():
            await self.session.commit()
        await WatchTimeService(self.session).process_playback_event(
            self.server, event, app=self.app, commit=True
        )

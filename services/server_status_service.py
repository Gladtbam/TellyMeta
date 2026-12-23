"""媒体服务器在线状态与维护公告。"""

import asyncio
import time
from collections.abc import Collection
from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import utc_now
from models.schemas import AnnouncementDto, AnnouncementPublishDto, ServerStatusDto
from repositories.config_repo import ConfigRepository
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from services.media_service import MediaService
from services.notification_renderer import ServiceAnnouncementPayload
from services.notification_service import NotificationService
from services.user_service import Result

PROBE_TTL_SECONDS = 60.0


async def probe_servers(app: Any, server_ids: Collection[int]) -> dict[int, bool]:
    """返回各媒体服务器是否在线；同一服务器 60 秒内只探测一次，并发请求共用结果。"""
    clients: dict[int, MediaService] = app.state.media_clients
    probes: dict[int, tuple[float, MediaService, asyncio.Task[bool]]] | None
    probes = getattr(app.state, "_server_probes", None)
    if probes is None:
        probes = app.state._server_probes = {}
    now = time.monotonic()
    for server_id in server_ids:
        client = clients.get(server_id)
        if client is None:
            probes.pop(server_id, None)
            continue
        cached = probes.get(server_id)
        # 修改服务器设置后会换用新的客户端，旧结果随之失效
        if (
            cached is None
            or cached[1] is not client
            or now - cached[0] > PROBE_TTL_SECONDS
        ):
            probes[server_id] = (now, client, asyncio.create_task(client.is_online()))
    return {
        # 某个请求中途取消时，不能连带取消其他请求正在等待的探测
        server_id: await asyncio.shield(probes[server_id][2])
        if server_id in probes
        else False
        for server_id in server_ids
    }


class ServerStatusService:
    """供成员查看的服务状态，以及管理员发布的公告。"""

    def __init__(self, app: Any, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.config_repo = ConfigRepository(session)

    async def get_member_servers(self, user_id: int) -> list[ServerStatusDto]:
        """返回成员已有账号的媒体服务器及其在线状态。"""
        accounts = await MediaRepository(self.session).get_all_by_id(user_id)
        owned = {account.server_id for account in accounts}
        servers = [
            (server.id, server.name)
            for server in await ServerRepository(self.session).get_all_enabled()
            if server.id in owned
        ]
        # 探测媒体服务器期间不占用数据库连接
        await self.session.rollback()
        online = await probe_servers(self.app, [server_id for server_id, _ in servers])
        return [
            ServerStatusDto(id=server_id, name=name, is_online=online[server_id])
            for server_id, name in servers
        ]

    async def get_announcement(
        self, now: datetime | None = None
    ) -> AnnouncementDto | None:
        """返回当前公告；没有公告或已过预计结束时间时返回 ``None``。"""
        raw = await self.config_repo.get_settings(ConfigRepository.KEY_ANNOUNCEMENT)
        if not raw:
            return None
        try:
            announcement = AnnouncementDto.model_validate_json(raw)
        except ValidationError:
            return None
        if announcement.ends_at and announcement.ends_at <= (now or utc_now()):
            return None
        return announcement

    async def publish(self, draft: AnnouncementPublishDto) -> Result:
        """发布公告并替换现有公告，可同时发到群组。"""
        now = utc_now()
        if draft.ends_at is not None and draft.ends_at <= now:
            return Result(False, "预计结束时间需要晚于现在。")
        announcement = AnnouncementDto(
            text=draft.text, published_at=now, ends_at=draft.ends_at
        )
        await self.config_repo.set_settings(
            ConfigRepository.KEY_ANNOUNCEMENT, announcement.model_dump_json()
        )
        return await self._send_to_group(
            "公告已发布",
            ServiceAnnouncementPayload(text=draft.text, ends_at=draft.ends_at),
            enabled=draft.notify_group,
        )

    async def end(self, *, notify_group: bool) -> Result:
        """结束当前公告，可同时在群组中告知维护已结束。"""
        announcement = await self.get_announcement()
        if announcement is None:
            return Result(False, "当前没有公告。")
        await self.config_repo.set_settings(ConfigRepository.KEY_ANNOUNCEMENT, "")
        return await self._send_to_group(
            "公告已结束",
            ServiceAnnouncementPayload(text=announcement.text, is_finished=True),
            enabled=notify_group,
        )

    async def _send_to_group(
        self, done: str, payload: ServiceAnnouncementPayload, *, enabled: bool
    ) -> Result:
        if not enabled:
            return Result(True, f"{done}。")
        sent = await NotificationService(self.app).emit_sync(
            payload, session=self.session
        )
        if sent:
            return Result(True, f"{done}，并已发送到群组。")
        return Result(
            True, f"{done}，但没有发送到群组，请检查「通知路由」中的维护公告设置。"
        )

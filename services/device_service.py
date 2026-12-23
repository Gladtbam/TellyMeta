"""成员查看并移除自己媒体账号的登录设备。"""

import httpx2
from sqlalchemy.ext.asyncio import AsyncSession

from core.errors import ApiError
from models.schemas import MediaDeviceDto
from repositories.media_repo import MediaRepository
from services.media_service import MediaDevice, MediaService


def _server_unavailable() -> ApiError:
    return ApiError(
        503, "MEDIA_SERVER_UNAVAILABLE", "媒体服务器暂时无法连接，请稍后再试。"
    )


def _sign_out_failed() -> ApiError:
    return ApiError(
        502,
        "DEVICE_SIGN_OUT_FAILED",
        "媒体服务器没有完成操作，请稍后再试，或重置密码让全部设备退出。",
    )


class DeviceService:
    """只操作会话归属本人账号的设备，设备归属以媒体服务器返回的数据为准。"""

    def __init__(
        self, media_clients: dict[int, MediaService], session: AsyncSession
    ) -> None:
        self.media_clients = media_clients
        self.media_repo = MediaRepository(session)

    async def _get_devices(
        self, user_id: int, server_id: int
    ) -> tuple[MediaService, list[MediaDevice]]:
        account = await self.media_repo.get_by_id(user_id, server_id)
        client = self.media_clients.get(server_id)
        if account is None or client is None:
            raise _server_unavailable()
        media_id = account.media_id
        # 请求媒体服务器期间不占用数据库连接
        await self.media_repo.end_clean_read_tx()
        try:
            return client, await client.get_user_devices(media_id)
        except (httpx2.HTTPError, ValueError) as exc:
            # 反向代理的错误页等无法解析的内容会抛出 ValueError
            raise _server_unavailable() from exc

    async def list_devices(self, user_id: int, server_id: int) -> list[MediaDeviceDto]:
        """返回本人账号的登录设备：正在播放的在前，其余按最近活动排序。"""
        _, devices = await self._get_devices(user_id, server_id)
        devices.sort(
            key=lambda device: (
                device.now_playing is not None,
                device.last_active_at.timestamp() if device.last_active_at else 0.0,
            ),
            reverse=True,
        )
        return [
            MediaDeviceDto(
                session_id=device.session_id,
                device_name=device.device_name,
                client=device.client,
                ip=device.ip,
                last_active_at=device.last_active_at,
                now_playing=device.now_playing,
                is_paused=device.is_paused,
            )
            for device in devices
        ]

    async def sign_out(self, user_id: int, server_id: int, session_id: str) -> bool:
        """停止播放并使设备退出登录；设备已不在线时返回 ``False``。"""
        client, devices = await self._get_devices(user_id, server_id)
        device = next((d for d in devices if d.session_id == session_id), None)
        if device is None:
            return False
        try:
            signed_out = await client.sign_out_device(device)
        except httpx2.HTTPError as exc:
            raise _sign_out_failed() from exc
        if not signed_out:
            raise _sign_out_failed()
        return True

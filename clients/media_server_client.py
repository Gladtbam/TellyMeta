import asyncio
import contextlib
import secrets
import string
from abc import abstractmethod
from collections.abc import AsyncGenerator
from typing import Any, ClassVar, override

import httpx2
from loguru import logger
from pydantic import BaseModel, TypeAdapter

from clients.api_key_client import ApiKeyClient
from clients.media_service import ActiveSession, MediaDevice, MediaService
from clients.session_parser import parse_active_sessions, parse_user_devices
from models.protocols import BaseItem, DeviceInfo, Library, User

_PASSWORD_ALPHABET = string.ascii_letters + string.digits
_PASSWORD_LENGTH = 12
_ITEM_PAGE_SIZE = 200
_PROBE_TIMEOUT_SECONDS = 5.0
# 两种服务器记录登录失败与锁定的策略字段；LockedOutDate 仅 Emby 有
_LOCKOUT_FIELDS = ("InvalidLoginAttemptCount", "LockedOutDate")


def generate_password() -> str:
    """使用密码学安全的随机数生成器构造初始/重置密码。"""
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(_PASSWORD_LENGTH))


class MediaServerClient[
    UserT: User,
    ItemT: BaseItem,
    LibraryT: Library,
    DeviceInfoT: DeviceInfo,
](ApiKeyClient, MediaService[UserT, ItemT, LibraryT, DeviceInfoT]):
    """Emby 与 Jellyfin 同源接口的公共实现。

    子类声明响应模型，并实现两端协议不同的部分（鉴权头、建号、改密、媒体项与媒体库查询）。
    """

    _status_path = "/System/Info"
    product_name: ClassVar[str]
    _user_model: ClassVar[type[BaseModel]]
    _policy_model: ClassVar[type[BaseModel]]
    _item_page_model: ClassVar[type[BaseModel]]
    _sessions_adapter: ClassVar[TypeAdapter[Any]]
    # 分页查询参数名：(递归, 起始下标, 每页数量)
    _page_params: ClassVar[tuple[str, str, str]]
    _device_id_param: ClassVar[str]

    def __init__(
        self,
        client: httpx2.AsyncClient,
        api_key: str,
        server_name: str | None = None,
    ) -> None:
        """初始化媒体服务器客户端。

        Args:
            client: 底层异步 HTTP 客户端实例。
            api_key: 媒体服务器 API 密钥。
            server_name: 服务器显示名称，缺省时使用产品名。
        """
        super().__init__(client, api_key)
        self.server_name = server_name or self.product_name

    @override
    async def delete_user(self, user_id: str) -> None:
        """删除用户。"""
        await self.delete(f"/Users/{user_id}")

    @override
    async def update_policy(
        self, user_id: str, policy: dict[str, Any], is_none: bool = False
    ) -> None:
        """更新用户策略。

        Args:
            user_id: 用户的唯一标识符。
            policy: 用户策略字典。
            is_none: 为 ``True`` 时剔除 ``None`` 字段并保留其余显式默认值；为 ``False`` 时仅序列化已设置字段。
        """
        # 使用 mode="json" 将 UUID、枚举与时间字段稳定序列化为 JSON 原生类型
        payload = self._policy_model(**policy).model_dump(
            exclude_none=is_none, exclude_unset=not is_none, mode="json"
        )
        await self.post(f"/Users/{user_id}/Policy", json=payload)

    @override
    async def get_item_image(
        self, item_id: str, image_type: str = "Primary"
    ) -> bytes | None:
        """获取媒体项的海报或封面图片字节流（404 或异常时静默返回 None）。

        Args:
            item_id: 媒体项 ID。
            image_type: 图像类型，默认 ``"Primary"``。

        Returns:
            图片字节内容；获取失败或无图时返回 ``None``。
        """
        if not item_id or self._client is None:
            return None
        headers = await self._apply_auth()
        headers["accept"] = "image/*"
        headers.pop("Content-Type", None)
        try:
            response = await self._client.get(
                f"/Items/{item_id}/Images/{image_type}",
                params={"maxWidth": 1000, "quality": 90},
                headers=headers,
            )
            if response.status_code != 200 or not response.content:
                return None
            content_type = (response.headers.get("content-type") or "").lower()
            if content_type and not content_type.startswith("image/"):
                return None
            return response.content
        except (httpx2.HTTPError, OSError) as exc:
            logger.debug(
                "获取 {} 媒体项 {} 图片失败: {}", self.product_name, item_id, exc
            )
            return None

    @override
    async def post_item_info(self, item_id: str, item_info: BaseItem) -> None:
        """更新指定媒体项的信息。"""
        await self.post(
            f"/Items/{item_id}",
            json=item_info.model_dump(exclude_unset=True, mode="json"),
        )

    @override
    async def get_user_info(self, user_id: str) -> UserT | None:
        """获取指定用户的信息，无响应内容时返回 ``None``。"""
        return await self.get(  # type: ignore[return-value]
            f"/Users/{user_id}", response_model=self._user_model
        )

    @override
    async def rename_user(self, user_id: str, name: str) -> None:
        """修改登录用户名。

        接口会用提交的内容覆盖整份用户资料，因此读取后只改用户名，其余原样提交，
        避免清空用户的播放与字幕偏好。

        Raises:
            ValueError: 用户不存在时抛出。
        """
        user = await self.get(f"/Users/{user_id}", parser=lambda data: data)
        if not user:
            raise ValueError(f"未找到用户 {user_id}，无法改名")
        await self._update_user(user_id, {**user, "Name": name})

    @abstractmethod
    async def _update_user(self, user_id: str, user: dict[str, Any]) -> None:
        """提交整份用户资料。"""
        raise NotImplementedError

    @override
    async def ban_or_unban(self, user_id: str, is_ban: bool = True) -> None:
        """封禁或解封用户；解封时一并清除登录失败记录，否则下一次输错密码会立即再次锁定。

        Args:
            user_id: 用户的唯一标识符。
            is_ban: 为 ``True`` 时封禁，否则解封。

        Raises:
            ValueError: 用户或其策略不存在时抛出。
        """
        user = await self.get_user_info(user_id)
        if user is None or user.Policy is None:
            logger.error("获取用户 {} 信息失败，无法进行封禁或解封操作", user_id)
            raise ValueError(f"未找到用户 {user_id}，无法进行封禁或解封操作")
        changes: dict[str, Any] = {"IsDisabled": is_ban}
        if not is_ban:
            fields = self._policy_model.model_fields
            changes |= {name: 0 for name in _LOCKOUT_FIELDS if name in fields}
        policy = user.Policy.model_copy(update=changes).model_dump()
        await self.update_policy(user_id, policy)

    @override
    async def lock_user(self, user_id: str) -> None:
        """立即阻止用户继续访问，直至重置密码并解除禁用。

        Emby 与 Jellyfin 均拒绝禁用管理员账号，故对管理员改为换成无人知晓的随机密码；
        服务器在禁用账号或修改密码时都会吊销该用户已签发的全部访问令牌。

        Raises:
            ValueError: 用户或其策略不存在时抛出。
        """
        user = await self.get_user_info(user_id)
        if user is None or user.Policy is None:
            raise ValueError(f"未找到用户 {user_id}，无法锁定")
        if user.Policy.IsAdministrator:
            await self.post_password(user_id)
            return
        policy = user.Policy.model_copy(update={"IsDisabled": True}).model_dump()
        await self.update_policy(user_id, policy)

    @override
    async def get_active_sessions(self) -> list[ActiveSession]:
        """获取当前正在播放的结构化活跃会话列表。

        Returns:
            仅包含存在 ``NowPlayingItem`` 的活跃会话；接口无内容响应（如 HTTP 204）时返回空列表。
        """
        response = await self.get(
            "/Sessions",
            parser=lambda data: parse_active_sessions(data, self._sessions_adapter),
        )
        return response or []

    @override
    async def is_online(self) -> bool:
        """探测服务器能否访问；不经过统一请求流程，因此不重试也不触发告警。"""
        try:
            # 客户端的超时只限制单次读取，响应极慢时仍会一直等待
            async with asyncio.timeout(_PROBE_TIMEOUT_SECONDS):
                response = await self._client.get("/System/Info/Public")
        except httpx2.HTTPError, TimeoutError:
            return False
        return response.status_code < 500

    @override
    async def get_user_devices(self, user_id: str) -> list[MediaDevice]:
        """返回最近使用该账号的设备，含空闲设备。"""
        devices = await self.get(
            "/Sessions", parser=lambda data: parse_user_devices(data, user_id)
        )
        return devices or []

    @override
    async def sign_out_device(self, device: MediaDevice) -> bool:
        """停止设备播放并吊销其登录凭据；服务器上找不到该设备时返回 ``False``。"""
        device_key = await self._find_device_key(device)
        if device_key is None:
            return False
        if device.now_playing is not None:
            # 部分客户端不支持远程停止，吊销凭据后播放同样会中断
            with contextlib.suppress(httpx2.HTTPError):
                await self.post(f"/Sessions/{device.session_id}/Playing/Stop")
        await self.delete("/Devices", params={self._device_id_param: device_key})
        return True

    async def _find_device_key(self, device: MediaDevice) -> str | None:
        """返回移除设备接口使用的设备标识。"""
        return device.device_id

    @override
    async def get_all_items(self) -> AsyncGenerator[ItemT]:
        """分页遍历媒体库中的所有媒体项。"""
        recursive_key, start_key, limit_key = self._page_params
        start_index = 0
        while True:
            page: Any = await self.get(
                "/Items",
                params={
                    recursive_key: "true",
                    start_key: start_index,
                    limit_key: _ITEM_PAGE_SIZE,
                },
                response_model=self._item_page_model,
            )
            if page is None or not page.Items:
                break
            for item in page.Items:
                yield item
            start_index += len(page.Items)
            if start_index >= (page.TotalRecordCount or 0):
                break

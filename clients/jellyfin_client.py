import secrets
import string
from collections.abc import AsyncGenerator
from typing import Any, override

import httpx2
from loguru import logger
from pydantic import TypeAdapter

from clients.base_client import AuthenticatedClient
from clients.session_parser import parse_active_sessions
from models.jellyfin import (
    BaseItemDto,
    BaseItemDtoQueryResult,
    DeviceInfoDto,
    PublicSystemInfo,
    SessionInfoDto,
    UserDto,
    UserPolicy,
    VirtualFolderInfo,
)
from models.protocols import BaseItem
from services.media_service import ActiveSession, MediaService

_PASSWORD_ALPHABET = string.ascii_letters + string.digits
_PASSWORD_LENGTH = 12


class JellyfinClient(
    AuthenticatedClient,
    MediaService[
        UserDto, BaseItemDto, VirtualFolderInfo, DeviceInfoDto, PublicSystemInfo
    ],
):
    """Jellyfin 客户端
    用于与 Jellyfin 媒体服务器交互。
    继承自 MediaService 抽象基类，提供获取和更新媒体项信息的方法。
    """

    _sessions_adapter = TypeAdapter(list[SessionInfoDto])

    def __init__(
        self,
        client: httpx2.AsyncClient,
        api_key: str,
        server_name: str = "Jellyfin",
        notify_topic_id: int | None = None,
    ) -> None:
        """初始化 JellyfinClient 实例。

        Args:
            client (httpx2.AsyncClient): 异步 HTTP 客户端实例。
            api_key (str): Jellyfin API 密钥，用于认证请求。
        """
        super().__init__(client)
        self._api_key = api_key
        self.server_name = server_name
        self.notify_topic_id = notify_topic_id

    @override
    async def _login(self) -> None:
        # Jellyfin 使用 API Key 进行认证，无需登录
        self._is_logged_in = True

    @override
    async def _apply_auth(self):
        return {
            "Authorization": f"MediaBrowser Token={self._api_key}",
            "accept": "application/json",
            "Content-Type": "application/json",
        }

    @override
    async def create(self, name: str) -> tuple[UserDto | None, str | None]:
        """创建用户。

        Args:
            name (str): 用户名。

        Returns:
            tuple[UserDto | None, str | None]: 创建成功的 Jellyfin 用户对象与随机密码，失败时返回 ``(None, None)``。
        """
        url = "/Users/New"
        # 使用密码学安全的随机数生成器构造初始密码，避免伪随机可预测风险
        pw = "".join(
            secrets.choice(_PASSWORD_ALPHABET) for _ in range(_PASSWORD_LENGTH)
        )
        payload = {"Name": name, "Password": pw}

        response = await self.post(url, json=payload, response_model=UserDto)
        if response is None:
            logger.error("创建用户 {} 失败: {}", name, response)
            return None, None

        logger.info("创建用户 {} 成功", name)
        return response, pw

    @override
    async def delete_user(self, user_id: str) -> None:
        """删除用户。
        Args:
            user_id (str): Jellyfin 用户的唯一标识符。
        """
        url = f"/Users/{user_id}"
        await self.delete(url)

    @override
    async def update_policy(
        self, user_id: str, policy: dict[str, Any], is_none: bool = False
    ) -> None:
        """更新 Jellyfin 用户策略。

        Args:
            user_id: Jellyfin 用户的唯一标识符。
            policy: 用户策略字典。
            is_none: 为 ``True`` 时剔除 ``None`` 字段并保留其余显式默认值；为 ``False`` 时仅序列化已设置字段。
        """
        url = f"/Users/{user_id}/Policy"
        # 显式使用 mode="json"，将 EnabledFolders/AccessSchedules 等 UUID 与枚举字段转为 JSON 原生类型
        payload = UserPolicy(**policy).model_dump(
            exclude_none=is_none,
            exclude_unset=not is_none,
            mode="json",
        )

        await self.post(url, json=payload)

    @override
    async def get_item_info(self, item_id: str) -> BaseItemDto | None:
        """获取媒体项信息。
        Args:
            item_id (str): 媒体项的唯一标识符。
        Returns:
            BaseItemDto: 媒体项对象，如果未找到则返回 None。
        """
        url = "/Items"
        fields = [
            "AirTime",
            "CanDelete",
            "CanDownload",
            "ChannelInfo",
            "Chapters",
            "Trickplay",
            "ChildCount",
            "CumulativeRunTimeTicks",
            "CustomRating",
            "DateCreated",
            "DateLastMediaAdded",
            "DisplayPreferencesId",
            "Etag",
            "ExternalUrls",
            "Genres",
            "ItemCounts",
            "MediaSourceCount",
            "MediaSources",
            "OriginalTitle",
            "Overview",
            "ParentId",
            "Path",
            "People",
            "PlayAccess",
            "ProductionLocations",
            "ProviderIds",
            "PrimaryImageAspectRatio",
            "RecursiveItemCount",
            "Settings",
            "SeriesStudio",
            "SortName",
            "SpecialEpisodeNumbers",
            "Studios",
            "Taglines",
            "Tags",
            "RemoteTrailers",
            "MediaStreams",
            "SeasonUserData",
            "DateLastRefreshed",
            "DateLastSaved",
            "RefreshState",
            "ChannelImage",
            "EnableMediaSourceDisplay",
            "Width",
            "Height",
            "ExtraIds",
            "LocalTrailerCount",
            "IsHD",
            "SpecialFeatureCount",
        ]
        params = {
            "recursive": "true",
            "fields": ", ".join(fields),
            "enableImages": "true",
            "enableUserData": "true",
            "ids": item_id,
        }
        response = await self.get(
            url, params=params, response_model=BaseItemDtoQueryResult
        )
        if response is None or response.TotalRecordCount == 0 or not response.Items:
            logger.warning("获取 Jellyfin 项目 {} 信息失败: {}", item_id, response)
            return None
        return response.Items[0]

    @override
    async def get_item_image(
        self, item_id: str, image_type: str = "Primary"
    ) -> bytes | None:
        """获取 Jellyfin 媒体项的海报或封面图片字节流（404 或异常时静默返回 None）。

        Args:
            item_id: Jellyfin 媒体项 ID。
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
            logger.debug("获取 Jellyfin 媒体项 {} 图片失败: {}", item_id, exc)
            return None

    @override
    async def post_item_info(self, item_id: str, item_info: BaseItem) -> None:
        """更新媒体项信息。
        Args:
            item_id (str): 媒体项的唯一标识符。
            item_info (BaseItemDto): 包含更新信息的媒体项对象。
        Returns:
            bool: 更新是否成功。
        """
        url = f"/Items/{item_id}"
        await self.post(url, json=item_info.model_dump(exclude_unset=True, mode="json"))

    @override
    async def get_user_info(self, user_id: str) -> UserDto | None:
        """获取用户信息。
        Args:
            user_id (str): Jellyfin 用户的唯一标识符。
        Returns:
            UserDto: 包含用户信息的响应数据。
        """
        url = f"/Users/{user_id}"
        return await self.get(url, response_model=UserDto)

    @override
    async def post_password(self, user_id: str, reset_password: bool = False) -> str:
        """更新用户密码。

        Args:
            user_id (str): Jellyfin 用户的唯一标识符。
            reset_password (bool): 是否重置密码，默认为 False。

        Returns:
            str: 本次生成并提交的新密码。
        """
        # 使用密码学安全的随机数生成器构造重置密码，避免伪随机可预测风险
        passwd = "".join(
            secrets.choice(_PASSWORD_ALPHABET) for _ in range(_PASSWORD_LENGTH)
        )
        url = "/Users/Password"
        params = {"userId": user_id}
        payload = {"NewPw": passwd, "ResetPassword": reset_password}
        await self.post(url, params=params, json=payload)
        return passwd

    @override
    async def ban_or_unban(self, user_id: str, is_ban: bool = True) -> None:
        """封禁或解封用户。
        Args:
            user_id (str): Jellyfin 用户的唯一标识符。
            is_ban (bool): 如果为 True 则封禁用户，否则解封用户。
        """
        user = await self.get_user_info(user_id)
        if user is not None and user.Policy is not None:
            policy = user.Policy.model_copy(update={"IsDisabled": is_ban}).model_dump()
            await self.update_policy(user_id, policy)
        else:
            logger.error("获取用户 {} 信息失败，无法进行封禁或解封操作", user_id)
            raise ValueError(f"未找到用户 {user_id}，无法进行封禁或解封操作")

    @override
    async def get_active_sessions(self) -> list[ActiveSession]:
        """获取 Jellyfin 当前正在播放的结构化活跃会话列表

        Returns:
            list[ActiveSession]: 仅包含存在 ``NowPlayingItem`` 的活跃会话列表；
            当接口无内容响应（如 HTTP 204）时返回空列表。
        """
        url = "/Sessions"
        response = await self.get(
            url,
            parser=lambda data: parse_active_sessions(data, self._sessions_adapter),
        )
        return response or []

    @override
    async def get_session_list(self) -> int:
        """获取用户在线数量。
        Returns:
            int: 在线用户数量。
        """
        return len(await self.get_active_sessions())

    @override
    async def get_libraries(self) -> list[VirtualFolderInfo] | None:
        """获取 Jellyfin 的媒体库列表。
        Returns:
            list[VirtualFolderInfo] | None: 返回媒体库信息的列表，如果查询失败则返回 None。
        """
        url = "/Library/VirtualFolders"
        response = await self.get(
            url,
            parser=lambda data: TypeAdapter(list[VirtualFolderInfo]).validate_python(
                data
            ),
        )
        if response is None:
            return None
        return response

    @override
    async def get_selectable_media_folders(self):
        raise NotImplementedError

    @override
    async def get_user_id_by_device_id(self, device_id: str) -> DeviceInfoDto | None:
        """通过设备 ID 获取用户 ID
        Args:
            device_id (str): Jellyfin 用户设备 ID
        Returns:
            DeviceInfoDto | None
        """
        url = "/Devices/Info"
        params = {"id": device_id}
        return await self.get(url, params=params, response_model=DeviceInfoDto)

    @override
    async def get_system_info_public(self) -> PublicSystemInfo | None:
        """获取 Jellyfin 公开信息"""
        url = "System/Info/Public"
        return await self.get(url, response_model=PublicSystemInfo)

    @override
    async def get_all_items(self) -> AsyncGenerator[BaseItemDto]:
        """获取 Jellyfin 媒体库中的所有媒体项。
        Yields:
            BaseItemDto: 媒体项对象。
        """
        url = "/Items"
        start_index = 0
        page_size = 200
        while True:
            params = {
                "recursive": "true",
                "startIndex": start_index,
                "limit": page_size,
            }
            response = await self.get(
                url, params=params, response_model=BaseItemDtoQueryResult
            )
            if response is None:
                break
            items = response.Items
            if not items:
                break
            for item in items:
                yield item
            start_index += len(items)
            if start_index >= (response.TotalRecordCount or 0):
                break

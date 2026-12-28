from typing import Any, override

from loguru import logger
from pydantic import TypeAdapter

from clients.base_client import list_parser
from clients.media_server_client import MediaServerClient, generate_password
from models.jellyfin import (
    BaseItemDto,
    BaseItemDtoQueryResult,
    DeviceInfoDto,
    SessionInfoDto,
    UserDto,
    UserPolicy,
    VirtualFolderInfo,
)


class JellyfinClient(
    MediaServerClient[UserDto, BaseItemDto, VirtualFolderInfo, DeviceInfoDto]
):
    """Jellyfin 媒体服务器客户端"""

    product_name = "Jellyfin"
    _user_model = UserDto
    _policy_model = UserPolicy
    _item_page_model = BaseItemDtoQueryResult
    _sessions_adapter = TypeAdapter(list[SessionInfoDto])
    _page_params = ("recursive", "startIndex", "limit")
    _device_id_param = "id"

    @override
    async def _apply_auth(self):
        return {
            "Authorization": f"MediaBrowser Token={self.api_key}",
            "accept": "application/json",
            "Content-Type": "application/json",
        }

    @override
    def is_login_locked(self, user: UserDto) -> bool:
        """Jellyfin 在失败次数达到上限时直接停用账号，没有单独的锁定标记。

        停用后不再累计失败次数，因此手动停用的账号达不到上限；上限为 -1 表示不锁定。
        """
        policy = user.Policy
        if policy is None or not policy.IsDisabled:
            return False
        limit = policy.LoginAttemptsBeforeLockout or 0
        return 0 < limit <= (policy.InvalidLoginAttemptCount or 0)

    @override
    async def create(self, name: str) -> tuple[UserDto | None, str | None]:
        """创建用户。

        Args:
            name (str): 用户名。

        Returns:
            tuple[UserDto | None, str | None]: 创建成功的 Jellyfin 用户对象与随机密码，失败时返回 ``(None, None)``。
        """
        url = "/Users/New"
        pw = generate_password()
        payload = {"Name": name, "Password": pw}

        response = await self.post(url, json=payload, response_model=UserDto)
        if response is None:
            logger.error("创建用户 {} 失败: {}", name, response)
            return None, None

        logger.info("创建用户 {} 成功", name)
        return response, pw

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
    async def _update_user(self, user_id: str, user: dict[str, Any]) -> None:
        await self.post("/Users", params={"userId": user_id}, json=user)

    @override
    async def list_users(self) -> list[UserDto]:
        """获取服务器上的全部用户。"""
        return await self.get("/Users", parser=list_parser(UserDto)) or []

    @override
    async def post_password(self, user_id: str) -> str:
        """为用户生成并设置新密码，返回新密码明文。"""
        passwd = generate_password()
        await self.post(
            "/Users/Password",
            params={"userId": user_id},
            json={"NewPw": passwd, "ResetPassword": False},
        )
        return passwd

    @override
    async def get_libraries(self) -> list[VirtualFolderInfo] | None:
        """获取 Jellyfin 的媒体库列表。
        Returns:
            list[VirtualFolderInfo] | None: 返回媒体库信息的列表，如果查询失败则返回 None。
        """
        url = "/Library/VirtualFolders"
        response = await self.get(
            url,
            parser=list_parser(VirtualFolderInfo),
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

from typing import Any, override

import httpx2
from loguru import logger
from pydantic import BaseModel, TypeAdapter

from clients.base_client import list_parser
from clients.media_server_client import MediaServerClient, generate_password
from clients.media_service import MediaDevice
from models.emby import (
    BaseItemDto,
    DeviceInfo,
    MediaFolder,
    QueryResultBaseItemDto,
    QueryResultUserDto,
    QueryResultVirtualFolderInfo,
    SessionInfo,
    UserDto,
    UserPolicy,
    VirtualFolderInfo,
)


class _DevicePage(BaseModel):
    """``/Devices`` 响应"""

    Items: list[DeviceInfo] = []


class EmbyClient(
    MediaServerClient[UserDto, BaseItemDto, VirtualFolderInfo, DeviceInfo]
):
    """Emby 媒体服务器客户端"""

    product_name = "Emby"
    _user_model = UserDto
    _policy_model = UserPolicy
    _item_page_model = QueryResultBaseItemDto
    _sessions_adapter = TypeAdapter(list[SessionInfo])
    _page_params = ("Recursive", "StartIndex", "Limit")
    _device_id_param = "Id"

    @override
    async def _apply_auth(self):
        return {
            "X-Emby-Token": self.api_key,
            "accept": "application/json",
            "Content-Type": "application/json",
        }

    @override
    def is_login_locked(self, user: UserDto) -> bool:
        """Emby 只在短时间内拒绝登录并记录锁定时间，不会停用账号；被停用的账号都是手动停用。"""
        policy = user.Policy
        return bool(policy and not policy.IsDisabled and policy.LockedOutDate)

    @override
    async def create(self, name: str) -> tuple[UserDto | None, str | None]:
        """创建用户并设置随机初始密码；设置密码失败时清理已创建的账户。

        Args:
            name: 用户名。

        Returns:
            创建成功的用户对象与初始密码；服务器未返回用户时为 ``(None, None)``。
        """
        response = await self.post(
            "/Users/New", json={"Name": name}, response_model=UserDto
        )
        if response is None or not response.Id:
            logger.error("创建用户 {} 失败: {}", name, response)
            return None, None

        logger.info("创建用户 {} 成功", name)
        try:
            return response, await self.post_password(response.Id)
        except httpx2.HTTPError, ValueError:
            logger.error(
                "用户 {} 密码设置异常，尝试清理已创建的 Emby 账户 {}", name, response.Id
            )
            try:
                await self.delete_user(response.Id)
            except (httpx2.HTTPError, ValueError) as cleanup_err:
                logger.error("清理 Emby 账户 {} 失败: {}", response.Id, cleanup_err)
            raise

    @override
    async def get_item_info(self, item_id: str) -> BaseItemDto | None:
        """获取指定媒体项的信息。

        Args:
            item_id (str): 媒体项的唯一标识符。

        Returns:
            BaseItemDto: 媒体项对象，如果未找到则返回 None。
        """
        url = "/Items"
        fields = [
            "ProductionYear",
            "Budget",
            "Chapters",
            "DateCreated",
            "PremiereDate",
            "Genres",
            "HomePageUrl",
            "IndexOptions",
            "MediaSources",
            "MediaStreams",
            "OfficialRating",
            "Overview",
            "ParentId",
            "Path",
            "People",
            "ProviderIds",
            "PrimaryImageAspectRatio",
            "Revenue",
            "SortName",
            "Studios",
            "Taglines",
            "CommunityRating",
            "CriticRating",
            # 回写时会提交整个条目，缺少以下字段会清空用户设置的标签、原名、分级与字段锁定
            "Tags",
            "OriginalTitle",
            "CustomRating",
            "Settings",
        ]
        params = {
            "Recursive": "true",
            "Fields": ", ".join(fields),
            "EnableImages": "true",
            "EnableUserData": "true",
            "Ids": item_id,
        }

        response = await self.get(
            url, params=params, response_model=QueryResultBaseItemDto
        )
        if response is None or response.TotalRecordCount == 0 or not response.Items:
            logger.warning("获取 Emby 项目 {} 信息失败: {}", item_id, response)
            return None
        return response.Items[0]

    @override
    async def _update_user(self, user_id: str, user: dict[str, Any]) -> None:
        await self.post(f"/Users/{user_id}", json=user)

    @override
    async def list_users(self) -> list[UserDto]:
        """获取服务器上的全部用户。"""
        page = await self.get("/Users/Query", response_model=QueryResultUserDto)
        return (page.Items if page else None) or []

    @override
    async def post_password(self, user_id: str) -> str:
        """为用户生成并设置新密码，返回新密码明文。"""
        passwd = generate_password()
        await self.post(
            f"/Users/{user_id}/Password",
            json={"Id": user_id, "NewPw": passwd, "ResetPassword": False},
        )
        return passwd

    @override
    async def get_libraries(self) -> list[VirtualFolderInfo] | None:
        """获取 Emby 的媒体库列表。
        Returns:
            list[VirtualFolderInfo] | None: 返回媒体库信息的列表，如果查询失败则返回 None。
        """
        url = "/Library/VirtualFolders/Query"
        response = await self.get(url, response_model=QueryResultVirtualFolderInfo)
        if response is None:
            return None
        return response.Items

    @override
    async def get_selectable_media_folders(self) -> list[MediaFolder] | None:
        """获取 Emby 媒体文件夹"""
        url = "/Library/SelectableMediaFolders"
        return await self.get(
            url,
            parser=list_parser(MediaFolder),
        )

    @override
    async def _find_device_key(self, device: MediaDevice) -> str | None:
        """Emby 移除设备时使用服务器分配的标识，需要从设备列表中查出。"""
        page = await self.get("/Devices", response_model=_DevicePage)
        for item in page.Items if page else []:
            if (
                item.InternalId == device.internal_device_id
                if device.internal_device_id is not None and item.InternalId is not None
                else item.ReportedDeviceId == device.device_id
            ):
                return item.Id
        return None

    @override
    async def get_user_id_by_device_id(self, device_id: str) -> DeviceInfo | None:
        """通过设备 ID 获取用户 ID
        Args:
            device_id (str): Emby 用户设备 ID
        Returns:
            DeviceInfo | None
        """
        url = "/Devices/Info"
        params = {"Id": device_id}
        return await self.get(url, params=params, response_model=DeviceInfo)

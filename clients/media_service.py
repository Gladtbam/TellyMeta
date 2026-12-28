"""Emby 与 Jellyfin 客户端的统一契约。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

from models.emby import MediaFolder
from models.protocols import BaseItem, DeviceInfo, Library, User

if TYPE_CHECKING:
    pass


class ActiveSession(BaseModel):
    """统一的结构化活跃播放会话模型

    屏蔽 Emby 与 Jellyfin ``/Sessions`` 接口在用户标识、媒体项标识与播放状态上的
    数据结构差异，为 Emby 主动会话心跳与 Nginx 会话归因提供统一的上层契约。

    Attributes:
        user_id: 媒体平台用户 ID（Jellyfin UUID 统一归一化为标准字符串）。
        session_id: 会话 ID（对应 ``/Sessions`` 中的 ``Id``）。
        play_session_id: 播放会话 ID（来自 ``PlayState.PlaySessionId`` 或流地址参数，可用时提供）。
        device_id: 客户端设备 ID（``DeviceId``）。
        auth_token: 客户端认证令牌或 API Key（可用时提取，否则为 ``None``）。
        item_id: 当前正在播放的媒体项 ID（``NowPlayingItem.Id``）。
        is_paused: 当前是否处于暂停状态（缺失播放状态时默认为 ``False``）。
        position_ticks: 当前播放进度刻度（1 秒 = 10,000,000 ticks；不可用时为 ``None``）。
    """

    model_config = ConfigDict(frozen=True)

    user_id: str | None = None
    session_id: str | None = None
    play_session_id: str | None = None
    device_id: str | None = None
    auth_token: str | None = None
    item_id: str | None = None
    is_paused: bool = False
    position_ticks: int | None = None


class MediaDevice(BaseModel):
    """登录了某个媒体账号的设备"""

    model_config = ConfigDict(frozen=True)

    session_id: str
    device_id: str
    # Emby 内部设备编号，移除设备时用于精确定位；Jellyfin 没有
    internal_device_id: int | None = None
    device_name: str = ""
    client: str = ""
    ip: str = ""
    last_active_at: datetime | None = None
    # 正在播放的片名，空闲时为 None
    now_playing: str | None = None
    is_paused: bool = False


class MediaService[
    UserT: User,
    BaseItemT_co: BaseItem,
    LibraryT: Library,
    DeviceInfoT: DeviceInfo,
](ABC):
    """定义媒体服务的抽象基类"""

    server_name: str = "Unknown"

    @abstractmethod
    async def create(self, name: str) -> tuple[UserT | None, str | None]:
        """创建用户"""
        raise NotImplementedError

    @abstractmethod
    async def delete_user(self, user_id: str) -> None:
        """删除用户"""
        raise NotImplementedError

    @abstractmethod
    async def update_policy(
        self, user_id: str, policy: dict[str, Any], is_none: bool = False
    ) -> None:
        """更新用户策略"""
        raise NotImplementedError

    @abstractmethod
    async def get_item_info(self, item_id: str) -> BaseItemT_co | None:
        """获取媒体项信息"""
        raise NotImplementedError

    async def get_item_image(
        self, item_id: str, image_type: str = "Primary"
    ) -> bytes | None:
        """获取指定媒体项的海报/封面图片字节流（默认返回 None，由具体客户端按需覆写）。

        Args:
            item_id: 媒体项唯一 ID。
            image_type: 图像类型（如 ``"Primary"``、``"Backdrop"``）。

        Returns:
            图片二进制字节内容；不存在或不支持时返回 ``None``。
        """
        return None

    @abstractmethod
    async def post_item_info(self, item_id: str, item_info: BaseItem) -> None:
        """更新媒体项信息"""
        raise NotImplementedError

    @abstractmethod
    async def list_users(self) -> list[UserT]:
        """获取服务器上的全部用户"""
        raise NotImplementedError

    @abstractmethod
    async def lock_user(self, user_id: str) -> None:
        """立即阻止用户继续访问，直至重置密码并解除禁用"""
        raise NotImplementedError

    @abstractmethod
    async def get_user_info(self, user_id: str) -> UserT | None:
        """获取用户信息"""
        raise NotImplementedError

    @abstractmethod
    async def post_password(self, user_id: str) -> str:
        """生成并设置用户新密码，返回新密码明文"""
        raise NotImplementedError

    @abstractmethod
    async def rename_user(self, user_id: str, name: str) -> None:
        """修改登录用户名，密码与其他资料不变"""
        raise NotImplementedError

    @abstractmethod
    async def ban_or_unban(self, user_id: str, is_ban: bool = True) -> None:
        """封禁或解封用户"""
        raise NotImplementedError

    @abstractmethod
    def is_login_locked(self, user: UserT) -> bool:
        """账号是否因多次输错密码被服务器锁定；在服务器后台手动停用的不算"""
        raise NotImplementedError

    @abstractmethod
    async def get_active_sessions(self) -> list[ActiveSession]:
        """获取当前正在播放的结构化活跃会话列表

        仅返回包含 ``NowPlayingItem`` 的播放会话（含播放中与暂停中），过滤空闲会话。

        Returns:
            统一规范化后的 ``ActiveSession`` 列表。
        """
        raise NotImplementedError

    @abstractmethod
    async def is_online(self) -> bool:
        """探测服务器能否访问；不重试，也不触发运维告警。"""
        raise NotImplementedError

    @abstractmethod
    async def get_user_devices(self, user_id: str) -> list[MediaDevice]:
        """返回最近使用该账号的设备，含空闲设备。"""
        raise NotImplementedError

    @abstractmethod
    async def sign_out_device(self, device: MediaDevice) -> bool:
        """停止设备播放并吊销其登录凭据；服务器上找不到该设备时返回 ``False``。"""
        raise NotImplementedError

    @abstractmethod
    async def get_libraries(self) -> Sequence[LibraryT] | None:
        """获取媒体库列表"""
        raise NotImplementedError

    @abstractmethod
    async def get_selectable_media_folders(self) -> list[MediaFolder] | None:
        """获取 Emby 媒体文件夹
        仅 Emby
        """
        raise NotImplementedError

    @abstractmethod
    async def get_user_id_by_device_id(self, device_id: str) -> DeviceInfoT | None:
        """ "通过设备 ID 获取用户 ID"""
        raise NotImplementedError

    @abstractmethod
    def get_all_items(self) -> AsyncIterator[BaseItemT_co]:
        """获取所有媒体项的异步生成器"""
        raise NotImplementedError

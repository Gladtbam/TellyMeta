from typing import override

import httpx2
from pydantic import BaseModel

from clients.api_key_client import ApiKeyClient
from clients.base_client import list_parser


class ArrClient[RootFolderT: BaseModel, QualityProfileT: BaseModel](ApiKeyClient):
    """Sonarr / Radarr v3 API 的公共客户端：鉴权头、路径映射与通用资源查询。"""

    _status_path = "/api/v3/system/status"
    _root_folder_model: type[RootFolderT]
    _quality_profile_model: type[QualityProfileT]

    def __init__(
        self,
        client: httpx2.AsyncClient,
        api_key: str,
        server_name: str = "Arr",
        path_mappings: dict[str, str] | None = None,
    ) -> None:
        """初始化 Arr 客户端。

        Args:
            client: 底层异步 HTTP 客户端实例。
            api_key: Arr API Key。
            server_name: 服务器显示名称。
            path_mappings: 远端路径前缀到本地路径前缀的映射。
        """
        super().__init__(client, api_key)
        self.server_name = server_name
        self.path_mappings = path_mappings or {}

    @override
    async def _apply_auth(self) -> dict[str, str]:
        return {
            "X-Api-Key": self.api_key,
            "accept": "application/json",
            "Content-Type": "application/json",
        }

    def map_remote_path(self, remote_path: str) -> str | None:
        """按最长前缀匹配映射远端路径；没有任何规则命中时返回 ``None``。

        仅在完整路径段边界上匹配，避免 ``/tv`` 误命中 ``/tv-anime``。
        """
        best: tuple[str, str] | None = None
        for remote, local in self.path_mappings.items():
            prefix = remote.rstrip("/\\")
            boundary = remote_path[len(prefix) : len(prefix) + 1]
            if (
                remote_path.startswith(prefix)
                and boundary in ("", "/", "\\")
                and (best is None or len(prefix) > len(best[0]))
            ):
                best = (prefix, local.rstrip("/\\"))
        if best is None:
            return None
        prefix, local = best
        return f"{local}{remote_path[len(prefix) :]}" or remote_path

    def to_local_path(self, remote_path: str | None) -> str | None:
        """将远端路径转换为本地路径；没有规则命中时原样返回。"""
        if not remote_path:
            return remote_path
        return self.map_remote_path(remote_path) or remote_path

    async def get_root_folders(self) -> list[RootFolderT] | None:
        """获取根文件夹列表；无响应内容时返回 ``None``。"""
        return await self.get(
            "/api/v3/rootfolder", parser=list_parser(self._root_folder_model)
        )

    async def get_quality_profiles(self) -> list[QualityProfileT] | None:
        """获取质量配置文件列表；无响应内容时返回 ``None``。"""
        return await self.get(
            "/api/v3/qualityprofile", parser=list_parser(self._quality_profile_model)
        )

"""媒体库的设置：绑定到 Sonarr/Radarr 用于求片，以及标记 NSFW 媒体库。"""

from collections.abc import Sequence
from typing import Any

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from clients.media_service import MediaService
from core.errors import ApiError
from models.orm import ServerInstance, ServerType
from models.schemas import (
    ArrServerDto,
    BindingDto,
    LibraryDto,
    NsfwLibraryDto,
    QualityProfileDto,
    RootFolderDto,
)
from repositories.binding_repo import BindingRepository
from repositories.server_repo import ServerRepository
from services.accounts.base import split_ids


def _library_id(library: Any) -> str | None:
    """媒体库的编号；Jellyfin 使用 ItemId，Emby 使用 Guid。"""
    return (
        getattr(library, "ItemId", None)
        or getattr(library, "Guid", None)
        or getattr(library, "Id", None)
    )


class LibrarySettingsService:
    """管理员对媒体库的设置。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.server_repo = ServerRepository(session)
        self.binding_repo = BindingRepository(session)

    async def _get_media_server(
        self, server_id: int
    ) -> tuple[ServerInstance, MediaService]:
        server = await self.server_repo.get_by_id(server_id)
        client = self.app.state.media_clients.get(server_id)
        if server is None or client is None:
            raise ApiError(404, "SERVER_NOT_FOUND", "没有这个媒体服务器，或它已停用")
        return server, client

    async def _load_libraries(self, client: MediaService) -> Sequence[Any]:
        return await client.get_libraries() or []

    async def list_libraries(self, server_id: int) -> list[LibraryDto]:
        """列出媒体库，以及各自绑定的 Sonarr/Radarr。"""
        _, client = await self._get_media_server(server_id)
        libraries = await self._load_libraries(client)
        arr_servers = {arr.id: arr for arr in await self._get_arr_servers()}
        bindings = {
            each.library_name: BindingDto(
                arr_id=each.arr_id,
                arr_name=arr.name if arr else "已删除的服务器",
                arr_type=arr.server_type if arr else "unknown",
                quality_profile_id=each.quality_profile_id,
                root_folder=each.root_folder,
            )
            for each in await self.binding_repo.get_by_media_id(server_id)
            for arr in [arr_servers.get(each.arr_id)]
        }
        return [
            LibraryDto(
                name=library.Name,
                id=_library_id(library),
                binding=bindings.get(library.Name),
            )
            for library in libraries
        ]

    async def _get_arr_servers(self) -> list[ServerInstance]:
        return [
            server
            for kind in (ServerType.SONARR, ServerType.RADARR)
            for server in await self.server_repo.get_by_type(kind)
        ]

    async def list_arr_servers(self) -> list[ArrServerDto]:
        """列出可以绑定的 Sonarr/Radarr。"""
        return [
            ArrServerDto(id=server.id, name=server.name, type=server.server_type)
            for server in await self._get_arr_servers()
        ]

    async def list_arr_resources(
        self, server_id: int
    ) -> tuple[list[QualityProfileDto], list[RootFolderDto]]:
        """列出一台 Sonarr/Radarr 的质量配置与根目录。"""
        state = self.app.state
        client = state.sonarr_clients.get(server_id) or state.radarr_clients.get(
            server_id
        )
        if client is None:
            raise ApiError(404, "SERVER_NOT_FOUND", "没有这个服务器，或它已停用")
        profiles = await client.get_quality_profiles() or []
        folders = await client.get_root_folders() or []
        return (
            [
                QualityProfileDto(id=each.id, name=each.name)
                for each in profiles
                if each.id is not None
            ],
            [
                RootFolderDto(id=each.id, path=each.path, freeSpace=each.freeSpace)
                for each in folders
                if each.path and each.id is not None
            ],
        )

    async def bind(
        self,
        server_id: int,
        library_name: str,
        *,
        arr_id: int,
        quality_profile_id: int,
        root_folder: str,
    ) -> None:
        """把媒体库绑定到 Sonarr/Radarr，此后可以在这里求片。"""
        if arr_id not in {server.id for server in await self._get_arr_servers()}:
            raise ApiError(404, "SERVER_NOT_FOUND", "所选的 Sonarr/Radarr 已不存在")
        await self.binding_repo.upsert(
            library_name=library_name,
            media_id=server_id,
            arr_id=arr_id,
            quality_profile_id=quality_profile_id,
            root_folder=root_folder,
        )

    async def unbind(self, server_id: int, library_name: str) -> None:
        """解除绑定，此后不能在这个媒体库求片。"""
        await self.binding_repo.delete(server_id, library_name)

    async def list_nsfw_libraries(self, server_id: int) -> list[NsfwLibraryDto]:
        """列出媒体库，以及是否标记为 NSFW。"""
        server, client = await self._get_media_server(server_id)
        marked = split_ids(server.nsfw_library_ids)
        return [
            NsfwLibraryDto(id=lib_id, name=library.Name, is_nsfw=lib_id in marked)
            for library in await self._load_libraries(client)
            if (lib_id := _library_id(library))
        ]

    async def set_nsfw(self, server_id: int, library_id: str, *, is_nsfw: bool) -> None:
        """标记或取消标记 NSFW 媒体库；重复提交相同状态不会改变结果。"""
        server, client = await self._get_media_server(server_id)
        libraries = set(split_ids(server.nsfw_library_ids)) - {library_id}
        # Emby 还要逐个屏蔽其中的子文件夹，编号为“媒体库_文件夹”
        folders = {
            folder
            for folder in split_ids(server.nsfw_sub_library_ids)
            if not folder.startswith(f"{library_id}_")
        }
        if is_nsfw:
            libraries.add(library_id)
            if server.server_type == ServerType.EMBY:
                folders.update(
                    f"{library_id}_{folder.Id}"
                    for library in await client.get_selectable_media_folders() or []
                    if library.Guid == library_id
                    for folder in library.SubFolders or []
                )
        await self.server_repo.update(
            server_id,
            nsfw_library_ids="|".join(sorted(libraries)),
            nsfw_sub_library_ids="|".join(sorted(folders)),
        )

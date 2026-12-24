"""TRaSH Guides 同步设置的数据访问。"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.orm import TrashSync


class TrashSyncRepository:
    """每台 Sonarr / Radarr 一条同步设置。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, server_id: int) -> TrashSync | None:
        """获取服务器的同步设置；从未保存过时返回 ``None``。"""
        return await self.session.get(TrashSync, server_id)

    async def list_all(self) -> Sequence[TrashSync]:
        """列出全部同步设置。"""
        return (await self.session.scalars(select(TrashSync))).all()

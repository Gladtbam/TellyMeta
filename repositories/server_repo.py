import secrets
from collections.abc import Sequence
from typing import Any, Literal

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.crypto import hash_token
from core.database import async_session
from models.orm import MEDIA_SERVER_TYPES, ServerInstance, UsedVerification

# 限量注册名额与外部验证记录在同一张表，以此前缀区分
_SLOT_PREFIX = "count:"


async def is_server_feature_enabled(server_id: int | None, feature: str) -> bool:
    """后台任务的服务器是否仍在启用，且开启了某项功能。

    Args:
        server_id: 目标服务器 ID；为 ``None`` 表示任务不属于任何服务器，视为已开启。
        feature: ``ServerInstance`` 上的开关字段名，例如 ``enable_llm_translate``。
    """
    if server_id is None:
        return True
    async with async_session() as session:
        server = await ServerRepository(session).get_by_id(server_id, fresh=True)
    return server is not None and server.is_enabled and bool(getattr(server, feature))


class ServerRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, **fields: Any) -> ServerInstance:
        """创建服务器记录并生成唯一 Webhook Token，未传字段使用模型默认值。"""
        instance = ServerInstance(webhook_token=secrets.token_urlsafe(32), **fields)
        self.session.add(instance)
        await self.session.commit()
        await self.session.refresh(instance)
        return instance

    async def get_all(self) -> Sequence[ServerInstance]:
        """获取所有服务器"""
        stmt = select(ServerInstance).order_by(ServerInstance.priority.desc())
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_all_enabled(self) -> Sequence[ServerInstance]:
        """获取已启用的服务器"""
        stmt = (
            select(ServerInstance)
            .where(ServerInstance.is_enabled.is_(True))
            .order_by(ServerInstance.priority.desc())
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_enabled_media_servers(self) -> Sequence[ServerInstance]:
        """获取所有启用的 Emby / Jellyfin 服务器"""
        stmt = select(ServerInstance).where(
            ServerInstance.server_type.in_(MEDIA_SERVER_TYPES),
            ServerInstance.is_enabled.is_(True),
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_by_type(self, server_type: str) -> Sequence[ServerInstance]:
        """根据类型获取服务器 (Sonarr/Radarr/Emby...)"""
        stmt = (
            select(ServerInstance)
            .where(
                ServerInstance.server_type == server_type,
                ServerInstance.is_enabled.is_(True),
            )
            .order_by(ServerInstance.priority.desc())
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_by_id(
        self, server_id: int, *, fresh: bool = False
    ) -> ServerInstance | None:
        """通过 ID 获取服务器

        Args:
            server_id: 媒体服务器 ID
            fresh: 为 ``True`` 时强制从数据库刷新配置，绕过会话身份映射缓存

        Returns:
            ``ServerInstance`` 实例，不存在时返回 ``None``
        """
        if not fresh:
            return await self.session.get(ServerInstance, server_id)
        stmt = (
            select(ServerInstance)
            .where(ServerInstance.id == server_id)
            .execution_options(populate_existing=True)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def get_by_token(self, token: str) -> ServerInstance | None:
        """通过 Webhook Token 获取服务器"""
        stmt = select(ServerInstance).where(
            ServerInstance.webhook_token_hash == hash_token(token)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def delete(self, server_id: int) -> None:
        """删除服务器"""
        server = await self.get_by_id(server_id)
        if server:
            await self.session.delete(server)
            await self.session.commit()

    async def update(self, server_id: int, **fields: Any) -> ServerInstance | None:
        """按列名更新服务器配置并提交，未传入的列保持不变。

        Returns:
            刷新后的 ``ServerInstance``；服务器不存在时返回 ``None``。

        Raises:
            AttributeError: 传入了模型中不存在的列名。
        """
        server = await self.get_by_id(server_id)
        if server is None:
            return None
        for name, value in fields.items():
            if name not in ServerInstance.__table__.columns:
                raise AttributeError(f"ServerInstance 不存在列: {name}")
            setattr(server, name, value)
        await self.session.commit()
        await self.session.refresh(server)
        return server

    async def take_registration_slot(
        self, server_id: int, user_id: int
    ) -> Literal["taken", "full", "used"]:
        """占用一个限量注册名额。

        每次开放注册，每人只能占用一次；否则反复注册再删除，一个人就能用完全部名额。

        Returns:
            ``taken`` 表示占用成功，``full`` 表示名额已用完，``used`` 表示此人已经占用过。
        """
        self.session.add(
            UsedVerification(
                server_id=server_id,
                verification_hash=f"{_SLOT_PREFIX}{user_id}",
                user_id=user_id,
            )
        )
        try:
            await self.session.flush()
        except IntegrityError:
            await self.session.rollback()
            return "used"
        taken = await self.session.scalar(
            update(ServerInstance)
            .where(
                ServerInstance.id == server_id,
                ServerInstance.registration_count_limit > 0,
            )
            .values(
                registration_count_limit=ServerInstance.registration_count_limit - 1
            )
            .returning(ServerInstance.id)
            .execution_options(synchronize_session="fetch")
        )
        if taken is None:
            await self.session.rollback()
            return "full"
        await self.session.commit()
        return "taken"

    async def forget_registration_slots(self, server_id: int) -> None:
        """重新开放限量注册时调用，之前占用过名额的人可以再次注册。"""
        await self.session.execute(
            delete(UsedVerification).where(
                UsedVerification.server_id == server_id,
                UsedVerification.verification_hash.startswith(_SLOT_PREFIX),
            )
        )
        await self.session.commit()

    async def return_registration_slot(self, server_id: int, user_id: int) -> None:
        """归还一个因注册失败而占用的限量名额。"""
        await self.release_verification(server_id, f"{_SLOT_PREFIX}{user_id}")
        await self.session.execute(
            update(ServerInstance)
            .where(ServerInstance.id == server_id)
            .values(
                registration_count_limit=ServerInstance.registration_count_limit + 1
            )
            .execution_options(synchronize_session="fetch")
        )
        await self.session.commit()

    async def is_verification_used(
        self, server_id: int, verification_hash: str
    ) -> bool:
        """返回指定指纹的外部验证是否已被占用。"""
        stmt = select(UsedVerification.server_id).where(
            UsedVerification.server_id == server_id,
            UsedVerification.verification_hash == verification_hash,
        )
        return (await self.session.execute(stmt)).first() is not None

    async def claim_verification(
        self, server_id: int, verification_hash: str, user_id: int
    ) -> bool:
        """占用一次外部验证，并发提交同一验证码时至多一人成功；已被使用时返回 ``False``。"""
        self.session.add(
            UsedVerification(
                server_id=server_id,
                verification_hash=verification_hash,
                user_id=user_id,
            )
        )
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            return False
        return True

    async def release_verification(
        self, server_id: int, verification_hash: str
    ) -> None:
        """释放因注册失败而占用的外部验证。"""
        await self.session.execute(
            delete(UsedVerification).where(
                UsedVerification.server_id == server_id,
                UsedVerification.verification_hash == verification_hash,
            )
        )
        await self.session.commit()

    async def toggle_enabled(self, server_id: int) -> ServerInstance | None:
        """切换启用/禁用状态"""
        server = await self.get_by_id(server_id)
        if server:
            server.is_enabled = not server.is_enabled
            await self.session.commit()
            await self.session.refresh(server)
        return server

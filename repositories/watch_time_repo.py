"""播放会话、已计入区间与每日时长的数据访问。

读取一律用 ``populate_existing`` 覆盖会话中的旧对象：计时在账号锁内进行，
等锁期间其他请求可能已经提交了新的状态。
"""

from datetime import date, datetime

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.media_utils import expand_media_id_candidates
from models.orm import (
    MediaPlaybackSession,
    MediaUser,
    MediaWatchDaily,
    MediaWatchInterval,
    ServerInstance,
    ServerType,
)


class WatchTimeRepository:
    """播放时长统计所需的查询；提交与回滚由业务服务决定。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _fresh_one[T](self, stmt: Select[T]) -> T | None:
        result = await self.session.execute(
            stmt.execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def _fresh_all[T](self, stmt: Select[T]) -> list[T]:
        result = await self.session.execute(
            stmt.execution_options(populate_existing=True)
        )
        return list(result.scalars().all())

    async def reload_server(self, server_id: int) -> ServerInstance | None:
        """强制刷新并返回服务器。"""
        return await self._fresh_one(
            select(ServerInstance).where(ServerInstance.id == server_id)
        )

    async def reload_media_user(self, user_id: int, server_id: int) -> MediaUser | None:
        """强制刷新并返回媒体账号；账号已删除时返回 ``None``。"""
        return await self._fresh_one(
            select(MediaUser).where(
                MediaUser.id == user_id, MediaUser.server_id == server_id
            )
        )

    async def find_media_user(
        self, server_id: int, media_user_id: str
    ) -> MediaUser | None:
        """按媒体侧用户标识查找已绑定的账号，兼容带与不带连字符的写法。"""
        return await self._fresh_one(
            select(MediaUser).where(
                MediaUser.server_id == server_id,
                MediaUser.media_id.in_(expand_media_id_candidates(media_user_id)),
            )
        )

    async def get_session(self, session_id: int) -> MediaPlaybackSession | None:
        """按主键强制刷新并返回播放会话。"""
        return await self._fresh_one(
            select(MediaPlaybackSession).where(MediaPlaybackSession.id == session_id)
        )

    async def find_session(
        self, server_id: int, session_key: str
    ) -> MediaPlaybackSession | None:
        """按服务器与会话键查找播放会话。"""
        return await self._fresh_one(
            select(MediaPlaybackSession).where(
                MediaPlaybackSession.server_id == server_id,
                MediaPlaybackSession.session_key == session_key,
            )
        )

    async def list_active_session_ids(
        self,
        server_id: int,
        *,
        last_event_before: datetime | None = None,
        playing_except_key: str | None = None,
    ) -> list[tuple[int, int]]:
        """列出服务器上活跃会话的 ``(会话 ID, 用户 ID)``，按用户排序以固定加锁顺序。

        Args:
            server_id: 媒体服务器 ID。
            last_event_before: 只返回最后上报早于该时间的会话。
            playing_except_key: 只返回未暂停的会话，并排除该会话键。
        """
        stmt = select(MediaPlaybackSession.id, MediaPlaybackSession.user_id).where(
            MediaPlaybackSession.server_id == server_id,
            MediaPlaybackSession.is_active.is_(True),
        )
        if last_event_before is not None:
            stmt = stmt.where(MediaPlaybackSession.last_event_at < last_event_before)
        if playing_except_key is not None:
            stmt = stmt.where(
                MediaPlaybackSession.is_paused.is_(False),
                MediaPlaybackSession.session_key != playing_except_key,
            )
        rows = await self.session.execute(
            stmt.order_by(
                MediaPlaybackSession.user_id.asc(), MediaPlaybackSession.id.asc()
            )
        )
        return [(int(row_id), int(user_id)) for row_id, user_id in rows.all()]

    async def has_active_sessions(self, server_id: int) -> bool:
        """服务器上是否仍有活跃会话，包括暂停中的。"""
        stmt = (
            select(MediaPlaybackSession.id)
            .where(
                MediaPlaybackSession.server_id == server_id,
                MediaPlaybackSession.is_active.is_(True),
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def list_active_accounts(
        self, server_id: int | None = None
    ) -> list[tuple[int, int]]:
        """列出有活跃会话的账号 ``(用户 ID, 服务器 ID)``；不指定服务器时返回全部。"""
        stmt = (
            select(MediaPlaybackSession.user_id, MediaPlaybackSession.server_id)
            .where(MediaPlaybackSession.is_active.is_(True))
            .distinct()
            .order_by(
                MediaPlaybackSession.server_id.asc(),
                MediaPlaybackSession.user_id.asc(),
            )
        )
        if server_id is not None:
            stmt = stmt.where(MediaPlaybackSession.server_id == server_id)
        rows = await self.session.execute(stmt)
        return [(user_id, sid) for user_id, sid in rows.all()]

    async def list_active_sessions_of(
        self, user_id: int, server_id: int
    ) -> list[MediaPlaybackSession]:
        """列出账号的全部活跃会话，最早计入的在前。"""
        return await self._fresh_all(
            select(MediaPlaybackSession)
            .where(
                MediaPlaybackSession.user_id == user_id,
                MediaPlaybackSession.server_id == server_id,
                MediaPlaybackSession.is_active.is_(True),
            )
            .order_by(MediaPlaybackSession.last_effective_at.asc())
        )

    async def list_active_server_ids(self) -> list[int]:
        """列出有活跃会话的服务器 ID。"""
        stmt = (
            select(MediaPlaybackSession.server_id)
            .where(MediaPlaybackSession.is_active.is_(True))
            .distinct()
            .order_by(MediaPlaybackSession.server_id.asc())
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def list_unheartbeatable_server_ids(self) -> list[int]:
        """列出仍有活跃会话、但不会再有心跳的服务器：已删除、已停用、关闭统计或不是 Emby。"""
        stmt = (
            select(MediaPlaybackSession.server_id)
            .outerjoin(
                ServerInstance, ServerInstance.id == MediaPlaybackSession.server_id
            )
            .where(
                MediaPlaybackSession.is_active.is_(True),
                or_(
                    ServerInstance.id.is_(None),
                    ServerInstance.is_enabled.is_(False),
                    ServerInstance.enable_watch_time.is_(False),
                    ServerInstance.server_type != ServerType.EMBY,
                ),
            )
            .distinct()
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def list_heartbeat_servers(self) -> list[ServerInstance]:
        """列出需要心跳的服务器：开启统计且有活跃会话的 Emby。"""
        stmt = (
            select(ServerInstance)
            .join(
                MediaPlaybackSession,
                and_(
                    MediaPlaybackSession.server_id == ServerInstance.id,
                    MediaPlaybackSession.is_active.is_(True),
                ),
            )
            .where(
                ServerInstance.server_type == ServerType.EMBY,
                ServerInstance.is_enabled.is_(True),
                ServerInstance.enable_watch_time.is_(True),
            )
            .distinct()
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def list_intervals(
        self, user_id: int, server_id: int
    ) -> list[MediaWatchInterval]:
        """列出账号仍保留的已计入区间，按起始时间排序。"""
        return await self._fresh_all(
            select(MediaWatchInterval)
            .where(
                MediaWatchInterval.user_id == user_id,
                MediaWatchInterval.server_id == server_id,
            )
            .order_by(MediaWatchInterval.start_at.asc())
        )

    async def get_daily(
        self, user_id: int, server_id: int, watch_date: date
    ) -> MediaWatchDaily | None:
        """返回账号某一天的累计时长记录。"""
        return await self._fresh_one(
            select(MediaWatchDaily).where(
                MediaWatchDaily.user_id == user_id,
                MediaWatchDaily.server_id == server_id,
                MediaWatchDaily.watch_date == watch_date,
            )
        )

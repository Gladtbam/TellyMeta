import json
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import to_utc, utc_now
from models.orm import MediaRequest, ServerInstance, ServerType, TelegramUser
from repositories.config_repo import ConfigRepository


class RequestRepository:
    """求片请求数据访问层"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, request_id: int) -> MediaRequest | None:
        """根据请求 ID 获取求片记录"""
        stmt = (
            select(MediaRequest)
            .where(MediaRequest.id == request_id)
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_user(
        self, user_id: int, limit: int = 50
    ) -> Sequence[MediaRequest]:
        """获取指定用户的求片记录，按创建时间倒序排列"""
        stmt = (
            select(MediaRequest)
            .where(MediaRequest.user_id == user_id)
            .order_by(MediaRequest.created_at.desc(), MediaRequest.id.desc())
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def has_pending_for_arr(
        self, arr_id: int, media_type: str, media_id: int
    ) -> bool:
        """检查目标 Arr 实例是否已存在同一媒体的未超时待审核求片

        说明：已超时的 pending 记录应由定时任务释放，此处仅把未超时的 pending
        视作有效去重冲突；若存在尚未被定时任务清理的过期记录，仍视为 pending
        直到定时任务或原子状态流转将其关闭，以保持与数据库唯一索引一致。
        """
        stmt = select(MediaRequest.id).where(
            MediaRequest.arr_id == arr_id,
            MediaRequest.media_type == media_type,
            MediaRequest.media_id == media_id,
            MediaRequest.status == "pending",
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def create_request(
        self,
        *,
        user_id: int,
        media_server_id: int,
        arr_id: int,
        library_name: str,
        media_type: str,
        media_id: int,
        title: str,
        reserved_cost: int,
        now: datetime | None = None,
    ) -> MediaRequest | None:
        """在同一事务内预留积分并创建待审核求片记录。

        Returns:
            新建的求片记录；积分不足时返回 ``None``，不产生任何写入。

        Raises:
            IntegrityError: 同一 Arr 实例已有相同媒体的待审核求片；会话已回滚，积分未扣除。
        """
        created_at = to_utc(now) if now is not None else utc_now()
        expire_days = (await ConfigRepository(self.session).get_policy_config())[
            "request_expire_days"
        ]
        req = MediaRequest(
            user_id=user_id,
            media_server_id=media_server_id,
            arr_id=arr_id,
            library_name=library_name,
            media_type=media_type,
            media_id=media_id,
            title=title,
            reserved_cost=reserved_cost,
            status="pending",
            cost_status="reserved",
            created_at=created_at,
            expires_at=created_at + timedelta(days=expire_days),
        )
        try:
            if reserved_cost > 0:
                charged = await self.session.scalar(
                    update(TelegramUser)
                    .where(
                        TelegramUser.id == user_id,
                        TelegramUser.score >= reserved_cost,
                    )
                    .values(score=TelegramUser.score - reserved_cost)
                    .returning(TelegramUser.id)
                    .execution_options(synchronize_session="fetch")
                )
                if charged is None:
                    await self.session.rollback()
                    return None
            self.session.add(req)
            await self.session.commit()
        except SQLAlchemyError:
            await self.session.rollback()
            raise
        await self.session.refresh(req)
        return req

    @staticmethod
    def parse_review_cards(raw_json: str | None) -> list[tuple[int, int]]:
        """解析审核卡片的 (会话 ID, 消息 ID) 列表；旧记录返回空列表。"""
        return [
            (int(chat), int(message)) for chat, message in json.loads(raw_json or "[]")
        ]

    async def record_review_cards(
        self, request_id: int, cards: Sequence[tuple[int, int]]
    ) -> None:
        """记录已发出的全部审核卡片，便于之后逐张更新状态。"""
        stmt = (
            update(MediaRequest)
            .where(MediaRequest.id == request_id)
            .values(
                topic_message_id=cards[0][1], review_cards_json=json.dumps(list(cards))
            )
            .execution_options(synchronize_session=False)
        )
        await self.session.execute(stmt)
        await self.session.commit()

    async def atomic_transition(
        self,
        request_id: int,
        *,
        from_status: str,
        to_status: str,
        cost_status: str,
        approver_name: str | None = None,
        fail_reason: str | None = None,
        user_id: int | None = None,
        require_unexpired: bool = False,
        now: datetime | None = None,
    ) -> MediaRequest | None:
        """原子流转求片状态；``cost_status="released"`` 时在同一事务内全额退回预留积分

        状态流转与退款同时成功或同时失败，因此并发审批、撤销与超时不会重复退款或漏退。

        Args:
            request_id (int): 求片记录 ID
            from_status (str): 期望的当前状态（通常为 "pending"）
            to_status (str): 目标状态
            cost_status (str): 目标积分状态（"reserved" / "settled" / "released"）
            approver_name (str | None): 处理人名称
            fail_reason (str | None): 失败或关闭原因
            user_id (int | None): 若提供，则额外校验请求归属该用户
            require_unexpired (bool): 若为 True，则仅在未超过 expires_at 时允许流转
            now (datetime | None): 当前时间，便于测试注入

        Returns:
            MediaRequest | None: 状态流转成功返回更新后的记录，条件不满足返回 None
        """
        current_time = to_utc(now) if now is not None else utc_now()
        conditions = [
            MediaRequest.id == request_id,
            MediaRequest.status == from_status,
        ]
        if user_id is not None:
            conditions.append(MediaRequest.user_id == user_id)
        if require_unexpired:
            conditions.append(MediaRequest.expires_at > current_time)

        values: dict[str, object] = {
            "status": to_status,
            "cost_status": cost_status,
        }
        if to_status in ("approved", "rejected", "canceled", "expired", "failed"):
            values["resolved_at"] = current_time
        if approver_name is not None:
            values["approver_name"] = approver_name
        if fail_reason is not None:
            values["fail_reason"] = fail_reason

        stmt = (
            update(MediaRequest)
            .where(*conditions)
            .values(**values)
            .returning(MediaRequest.id)
            .execution_options(synchronize_session="fetch")
        )
        result = await self.session.execute(stmt)
        if result.scalar_one_or_none() is None:
            await self.session.rollback()
            return None
        if cost_status == "released":
            reserved = (
                select(MediaRequest.user_id, MediaRequest.reserved_cost)
                .where(MediaRequest.id == request_id, MediaRequest.reserved_cost > 0)
                .cte("reserved")
            )
            await self.session.execute(
                update(TelegramUser)
                .where(TelegramUser.id == select(reserved.c.user_id).scalar_subquery())
                .values(
                    score=TelegramUser.score
                    + select(reserved.c.reserved_cost).scalar_subquery()
                )
                .execution_options(synchronize_session="fetch")
            )
        await self.session.commit()
        return await self.get_by_id(request_id)

    async def get_interrupted_ids(self) -> list[int]:
        """返回停留在 ``processing`` 的求片 ID；仅进程在审批途中退出时才会遗留。"""
        return list(
            await self.session.scalars(
                select(MediaRequest.id).where(MediaRequest.status == "processing")
            )
        )

    async def find_expired_pending(
        self, now: datetime | None = None
    ) -> Sequence[MediaRequest]:
        """查询所有已超过有效期但仍处于 pending 状态的求片记录"""
        current_time = to_utc(now) if now is not None else utc_now()
        stmt = (
            select(MediaRequest)
            .where(
                MediaRequest.status == "pending",
                MediaRequest.expires_at <= current_time,
            )
            .order_by(MediaRequest.id.asc())
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def has_uncompleted_approved(self, media_server_id: int) -> bool:
        """检查指定媒体服务器上是否存在已批准但尚未完成入库通知的求片记录。"""
        stmt = (
            select(MediaRequest.id)
            .where(
                MediaRequest.media_server_id == media_server_id,
                MediaRequest.status == "approved",
                MediaRequest.completed_at.is_(None),
            )
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def claim_approved_for_completion(
        self,
        *,
        media_server_id: int,
        exact_matches: Sequence[tuple[str, int]],
        non_radarr_tmdb_id: int | None = None,
        now: datetime | None = None,
    ) -> list[MediaRequest]:
        """原子查找并认领匹配的已批准未完结求片记录，并发入库时每条仅会被认领一次。

        Args:
            media_server_id: 目标 Emby/Jellyfin 服务器实例 ID。
            exact_matches: 精确匹配的 ``(media_type, media_id)`` 元组列表（如电影 ``tmdb``、剧集 ``tvdb``）。
            non_radarr_tmdb_id: 可选剧集 TMDB 回退 ID，仅匹配非 Radarr 实例以防电影与剧集 TMDB ID 数值碰撞。
            now: 可选当前时间戳，便于测试注入。

        Returns:
            本次成功原子写入 ``completed_at`` 的 ``MediaRequest`` 列表。
        """
        clauses = [
            and_(
                MediaRequest.media_type == media_type,
                MediaRequest.media_id == media_id,
            )
            for media_type, media_id in dict.fromkeys(exact_matches)
            if media_id > 0
        ]
        if non_radarr_tmdb_id is not None and non_radarr_tmdb_id > 0:
            non_radarr_ids = select(ServerInstance.id).where(
                ServerInstance.server_type != ServerType.RADARR
            )
            clauses.append(
                and_(
                    MediaRequest.media_type == "tmdb",
                    MediaRequest.media_id == non_radarr_tmdb_id,
                    MediaRequest.arr_id.in_(non_radarr_ids),
                )
            )
        if not clauses:
            return []

        current_time = to_utc(now) if now is not None else utc_now()
        stmt = (
            update(MediaRequest)
            .where(
                MediaRequest.media_server_id == media_server_id,
                MediaRequest.status == "approved",
                MediaRequest.completed_at.is_(None),
                or_(*clauses),
            )
            .values(completed_at=current_time)
            .returning(MediaRequest.id)
            .execution_options(synchronize_session="fetch")
        )
        result = await self.session.execute(stmt)
        claimed_ids = list(result.scalars().all())
        if not claimed_ids:
            await self.session.rollback()
            return []
        await self.session.commit()

        fetch_stmt = (
            select(MediaRequest)
            .where(MediaRequest.id.in_(claimed_ids))
            .order_by(MediaRequest.id.asc())
            .execution_options(populate_existing=True)
        )
        fetched = await self.session.execute(fetch_stmt)
        return list(fetched.scalars().all())

import json
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_utils import to_utc, utc_now
from models.orm import (
    MediaRequest,
    MediaRequestFollower,
    ScoreReason,
    ServerInstance,
    ServerType,
)
from repositories.config_repo import ConfigRepository
from repositories.score_repo import ScoreRepository

# 批准后超过此期限仍未收到入库通知的求片，视为媒体服务器没有配置通知，不再当作“等待入库”
_ARRIVAL_WAIT_DAYS = 90


class RequestRepository:
    """求片请求数据访问层"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.scores = ScoreRepository(session)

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

    @staticmethod
    def _is_open() -> ColumnElement[bool]:
        """待审核、审批中，或已批准但仍在等待入库。"""
        return or_(
            MediaRequest.status.in_(("pending", "processing")),
            and_(
                MediaRequest.status == "approved",
                MediaRequest.completed_at.is_(None),
                MediaRequest.resolved_at > utc_now() - timedelta(_ARRIVAL_WAIT_DAYS),
            ),
        )

    async def find_open_by_media(
        self, arr_id: int, media_type: str, media_ids: Collection[int]
    ) -> dict[int, MediaRequest]:
        """返回指定媒体尚未入库的求片，键为媒体 ID；同一媒体取最新一条。"""
        requests = await self.session.scalars(
            select(MediaRequest)
            .where(
                MediaRequest.arr_id == arr_id,
                MediaRequest.media_type == media_type,
                MediaRequest.media_id.in_(media_ids),
                self._is_open(),
            )
            .order_by(MediaRequest.id)
        )
        return {request.media_id: request for request in requests}

    async def add_follower(self, request_id: int, user_id: int) -> bool:
        """登记跟随者；重复登记视为成功，求片已结束或本人就是申请人时返回 ``False``。"""
        # 锁定求片记录：与处理结果并发时，要么赶在结束前登记并收到通知，要么登记失败
        locked = await self.session.scalar(
            update(MediaRequest)
            .where(
                MediaRequest.id == request_id,
                MediaRequest.user_id != user_id,
                self._is_open(),
            )
            .values(status=MediaRequest.status)
            .returning(MediaRequest.id)
            .execution_options(synchronize_session=False)
        )
        if locked is None:
            await self.session.rollback()
            return False
        self.session.add(MediaRequestFollower(request_id=request_id, user_id=user_id))
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
        return True

    async def remove_follower(self, request_id: int, user_id: int) -> bool:
        """取消跟随；原本就没有跟随时返回 ``False``。"""
        removed = await self.session.scalar(
            delete(MediaRequestFollower)
            .where(
                MediaRequestFollower.request_id == request_id,
                MediaRequestFollower.user_id == user_id,
            )
            .returning(MediaRequestFollower.request_id)
        )
        await self.session.commit()
        return removed is not None

    async def get_open_by_user(self, user_id: int) -> Sequence[MediaRequest]:
        """返回用户提交且尚未入库的求片。"""
        return (
            await self.session.scalars(
                select(MediaRequest)
                .where(MediaRequest.user_id == user_id, self._is_open())
                .order_by(MediaRequest.id)
            )
        ).all()

    async def hand_over(self, request_id: int) -> bool:
        """将求片转给最早登记的跟随者；没有跟随者时返回 ``False``。

        预留积分属于原申请人，转交后按免费求片处理，关闭时不会退给接手的人。
        """
        follower_ids = await self.get_follower_ids(request_id)
        if not follower_ids:
            return False
        await self.session.execute(
            update(MediaRequest)
            .where(MediaRequest.id == request_id)
            .values(user_id=follower_ids[0], reserved_cost=0)
            .execution_options(synchronize_session=False)
        )
        await self.session.execute(
            delete(MediaRequestFollower).where(
                MediaRequestFollower.request_id == request_id,
                MediaRequestFollower.user_id == follower_ids[0],
            )
        )
        await self.session.commit()
        return True

    async def count_recent_cancels(self, user_id: int, period: timedelta) -> int:
        """返回用户在最近一段时间内撤销的求片数量。"""
        return (
            await self.session.scalar(
                select(func.count()).where(
                    MediaRequest.user_id == user_id,
                    MediaRequest.status == "canceled",
                    MediaRequest.resolved_at > utc_now() - period,
                )
            )
            or 0
        )

    async def get_follower_ids(self, request_id: int) -> list[int]:
        """按登记先后返回全部跟随者。"""
        return list(
            await self.session.scalars(
                select(MediaRequestFollower.user_id)
                .where(MediaRequestFollower.request_id == request_id)
                .order_by(MediaRequestFollower.created_at)
            )
        )

    async def count_followers(self, request_ids: Collection[int]) -> dict[int, int]:
        """返回各求片的跟随人数，没有跟随者的不出现在结果中。"""
        rows = await self.session.execute(
            select(MediaRequestFollower.request_id, func.count())
            .where(MediaRequestFollower.request_id.in_(request_ids))
            .group_by(MediaRequestFollower.request_id)
        )
        return dict(rows.all())

    async def get_followed_ids(
        self, user_id: int, request_ids: Collection[int]
    ) -> set[int]:
        """返回指定求片中用户已登记想看的求片 ID。"""
        return set(
            await self.session.scalars(
                select(MediaRequestFollower.request_id).where(
                    MediaRequestFollower.user_id == user_id,
                    MediaRequestFollower.request_id.in_(request_ids),
                )
            )
        )

    async def get_followed(
        self, user_id: int, limit: int = 50
    ) -> Sequence[MediaRequest]:
        """返回用户跟随的求片，按提交时间倒序排列。"""
        return (
            await self.session.scalars(
                select(MediaRequest)
                .join(MediaRequestFollower)
                .where(MediaRequestFollower.user_id == user_id)
                .order_by(MediaRequest.created_at.desc(), MediaRequest.id.desc())
                .limit(limit)
                .execution_options(populate_existing=True)
            )
        ).all()

    async def get_pending(self, limit: int) -> Sequence[MediaRequest]:
        """返回等待审核的求片，最早提交的在前。"""
        return (
            await self.session.scalars(
                select(MediaRequest)
                .where(MediaRequest.status == "pending")
                .order_by(MediaRequest.created_at, MediaRequest.id)
                .limit(limit)
            )
        ).all()

    async def count_pending(self) -> int:
        """返回等待审核的求片数量。"""
        return (
            await self.session.scalar(
                select(func.count()).where(MediaRequest.status == "pending")
            )
            or 0
        )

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
        media_year: int | None = None,
        overview: str | None = None,
        now: datetime | None = None,
    ) -> MediaRequest | None:
        """在同一事务内预留积分并创建待审核求片记录。

        Returns:
            新建的求片记录；积分不足时返回 ``None``，不产生任何写入。

        Raises:
            IntegrityError: 同一 Arr 实例已有相同媒体的待审核求片；会话已回滚，积分未扣除。
        """
        created_at = to_utc(now) if now is not None else utc_now()
        expire_days = ConfigRepository.get_policy_config()["request_expire_days"]
        req = MediaRequest(
            user_id=user_id,
            media_server_id=media_server_id,
            arr_id=arr_id,
            library_name=library_name,
            media_type=media_type,
            media_id=media_id,
            title=title,
            media_year=media_year,
            overview=overview,
            reserved_cost=reserved_cost,
            status="pending",
            cost_status="reserved",
            created_at=created_at,
            expires_at=created_at + timedelta(days=expire_days),
        )
        try:
            if reserved_cost > 0 and not await self.scores.charge(
                user_id, reserved_cost, reason=ScoreReason.REQUEST, detail=title
            ):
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
            .returning(
                MediaRequest.user_id, MediaRequest.reserved_cost, MediaRequest.title
            )
            .execution_options(synchronize_session="fetch")
        )
        moved = (await self.session.execute(stmt)).one_or_none()
        if moved is None:
            await self.session.rollback()
            return None
        requester_id, reserved_cost, title = moved
        if cost_status == "released" and reserved_cost > 0:
            await self.scores.change(
                requester_id, reserved_cost, reason=ScoreReason.REQUEST, detail=title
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

    async def list_unsettled(self, server_id: int) -> list[tuple[int, str]]:
        """返回使用指定服务器、积分仍处于预留状态的求片 ID 与状态。"""
        rows = await self.session.execute(
            select(MediaRequest.id, MediaRequest.status)
            .where(
                or_(
                    MediaRequest.arr_id == server_id,
                    MediaRequest.media_server_id == server_id,
                ),
                MediaRequest.status.in_(("pending", "processing")),
            )
            .order_by(MediaRequest.id)
        )
        return [(request_id, status) for request_id, status in rows]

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

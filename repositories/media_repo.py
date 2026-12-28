from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.billing_anchor import (
    backfill_billing_cycle,
    calculate_registration_cycle,
    calculate_renewal_cycle,
)
from core.media_utils import expand_media_id_candidates
from core.time_utils import ensure_utc, to_utc, utc_now
from models.orm import MediaUser, ServerInstance
from repositories.config_repo import ConfigRepository

# 绑定的服务器管理员账号没有有效期概念，以固定的远期时间满足非空约束
ADMIN_BINDING_EXPIRES_AT = datetime(2099, 12, 31, tzinfo=UTC)


class MediaRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def end_clean_read_tx(self) -> None:
        """若当前会话仅存在未修改的只读事务快照，关闭该快照以读取最新已提交数据"""
        if self.session.in_transaction() and not (
            self.session.new or self.session.dirty or self.session.deleted
        ):
            await self.session.rollback()

    async def get_by_id(
        self, user_id: int, server_id: int, *, fresh: bool = False
    ) -> MediaUser | None:
        """通过 ID 获取媒体账号

        Args:
            user_id (int): Telegram 用户 ID
            server_id (int): 媒体服务器 ID
            fresh (bool): 为 ``True`` 时强制从数据库刷新记录，绕过会话身份映射缓存

        Returns:
            MediaUser | None: 如果找到账号则返回对象，否则返回 ``None``
        """
        if not fresh:
            return await self.session.get(MediaUser, (user_id, server_id))
        stmt = (
            select(MediaUser)
            .where(MediaUser.id == user_id, MediaUser.server_id == server_id)
            .execution_options(populate_existing=True)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def get_all_by_id(self, user_id: int) -> Sequence[MediaUser]:
        """获取指定 Telegram 用户的所有媒体账户
        Args:
            user_id (int): Telegram 用户ID
        Returns:
            Sequence[MediaUser]: 该用户的所有账户列表
        """
        stmt = select(MediaUser).where(MediaUser.id == user_id)
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_all_by_server_id(self, server_id: int) -> Sequence[MediaUser]:
        """获取指定服务器上的所有媒体账户

        Args:
            server_id (int): 服务器 ID

        Returns:
            Sequence[MediaUser]: 该服务器的所有媒体账户列表
        """
        stmt = select(MediaUser).where(MediaUser.server_id == server_id)
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_by_media_id(
        self, media_id: str, server_id: int | None = None
    ) -> MediaUser | None:
        """通过MediaUser ID获取 MediaUser 用户
        Args:
           media_id (str): Media 用户的Media ID
        Returns:
           MediaUser | None: 如果找到用户则返回用户对象，否则返回None
        """
        stmt = select(MediaUser).where(MediaUser.media_id == media_id)
        if server_id is not None:
            stmt = stmt.where(MediaUser.server_id == server_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def find_by_media_user(
        self, server_id: int, media_user_id: str
    ) -> MediaUser | None:
        """按媒体侧用户标识查找账号，兼容带与不带连字符的写法。"""
        stmt = (
            select(MediaUser)
            .where(
                MediaUser.server_id == server_id,
                MediaUser.media_id.in_(expand_media_id_candidates(media_user_id)),
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def find_by_media_name(
        self, server_id: int, media_name: str
    ) -> MediaUser | None:
        """按登录用户名查找账号，忽略大小写；有多个同名账号时返回 ``None``。"""
        stmt = (
            select(MediaUser)
            .where(
                MediaUser.server_id == server_id,
                func.lower(MediaUser.media_name) == media_name.strip().lower(),
            )
            .limit(2)
        )
        matches = (await self.session.execute(stmt)).scalars().all()
        return matches[0] if len(matches) == 1 else None

    async def find_user_id(self, server_id: int, media_user_id: str) -> int | None:
        """按媒体侧用户标识查找绑定的 Telegram 用户 ID，兼容带与不带连字符的写法。"""
        stmt = (
            select(MediaUser.id)
            .where(
                MediaUser.server_id == server_id,
                MediaUser.media_id.in_(expand_media_id_candidates(media_user_id)),
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def create(
        self,
        user_id: int,
        server_id: int,
        media_id: str,
        media_name: str,
        *,
        expiry_months: int = 1,
        now: datetime | None = None,
    ) -> MediaUser:
        """创建新的媒体账号，并按锚定自然月周期计算首期有效期与周期边界

        Args:
            user_id (int): 关联的 Telegram 用户 ID
            server_id (int): 服务器 ID
            media_id (str): 媒体账号在外部服务器上的 ID
            media_name (str): 媒体账号用户名
            expiry_months (int): 有效自然月数（默认 1，必须 >= 1）
            now (datetime | None): 可注入的当前时间（用于确定性测试）

        Returns:
            MediaUser: 创建的媒体账号对象
        """
        cycle = calculate_registration_cycle(months=expiry_months, now=now)
        media_user = MediaUser(
            id=user_id,
            server_id=server_id,
            media_id=media_id,
            media_name=media_name,
            expires_at=cycle.expires_at,
            anchor_day=cycle.anchor_day,
            cycle_started_at=cycle.cycle_started_at,
            next_reset_at=cycle.next_reset_at,
        )
        self.session.add(media_user)
        await self.session.commit()
        await self.session.refresh(media_user)
        return media_user

    async def create_admin_binding(
        self, user_id: int, server_id: int, media_id: str, media_name: str
    ) -> MediaUser:
        """登记绑定的服务器管理员账号；账期照常滚动以统计用量，有效期为固定的远期时间"""
        cycle = calculate_registration_cycle()
        media_user = MediaUser(
            id=user_id,
            server_id=server_id,
            media_id=media_id,
            media_name=media_name,
            expires_at=ADMIN_BINDING_EXPIRES_AT,
            anchor_day=cycle.anchor_day,
            cycle_started_at=cycle.cycle_started_at,
            next_reset_at=cycle.next_reset_at,
            is_admin_bound=True,
        )
        self.session.add(media_user)
        await self.session.commit()
        await self.session.refresh(media_user)
        return media_user

    async def set_media_name(
        self, account: MediaUser, media_name: str, *, use_free_rename: bool = False
    ) -> None:
        """保存媒体账号的新用户名，并按需用掉免费改名机会"""
        account.media_name = media_name
        if use_free_rename:
            account.free_rename = False
        await self.session.commit()

    async def lock_all_accounts(self, now: datetime) -> list[tuple[int, int, str]]:
        """将全部媒体账号置为安全锁定，并标记为等待外部媒体服务器执行

        新锁定的账号获得一次免费改名；已锁定的账号保留原锁定时间，也不会再次获得，
        但会重新执行一次外部禁用。

        Returns:
            本次新锁定账号的 ``(user_id, server_id, media_name)`` 列表。
        """
        newly_locked = await self.session.execute(
            update(MediaUser)
            .where(MediaUser.security_locked_at.is_(None))
            .values(security_locked_at=now, free_rename=True)
            .returning(MediaUser.id, MediaUser.server_id, MediaUser.media_name)
            .execution_options(synchronize_session=False)
        )
        accounts = [(int(uid), int(sid), str(name)) for uid, sid, name in newly_locked]
        await self.session.execute(
            update(MediaUser)
            .values(security_lock_pending=True)
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        return accounts

    async def list_pending_security_locks(self) -> list[tuple[int, int]]:
        """返回外部媒体服务器尚未完成安全锁定的 ``(user_id, server_id)`` 列表"""
        rows = await self.session.execute(
            select(MediaUser.id, MediaUser.server_id).where(
                MediaUser.security_lock_pending.is_(True)
            )
        )
        return [(int(uid), int(sid)) for uid, sid in rows]

    async def count_security_locks(self) -> tuple[int, int, int]:
        """返回 ``(账号总数, 安全锁定数, 等待外部执行数)``"""
        row = (
            await self.session.execute(
                select(
                    func.count(),
                    func.count(MediaUser.security_locked_at),
                    func.count(case((MediaUser.security_lock_pending.is_(True), 1))),
                ).select_from(MediaUser)
            )
        ).one()
        return int(row[0]), int(row[1]), int(row[2])

    async def clear_security_lock(self, media_user: MediaUser) -> None:
        """解除账号的安全锁定；显式写入两列，避免遗留并发写入的待执行标记"""
        await self.session.execute(
            update(MediaUser)
            .where(
                MediaUser.id == media_user.id,
                MediaUser.server_id == media_user.server_id,
            )
            .values(security_locked_at=None, security_lock_pending=False)
        )
        await self.session.commit()

    async def delete(self, media_user: MediaUser) -> None:
        """删除 Media 用户
        Args:
            media_user (MediaUser): 需要删除的 Media 用户对象
        """
        await self.session.delete(media_user)
        await self.session.commit()

    async def find_expired_for_ban(self) -> Sequence[MediaUser]:
        """查找所有已过期且尚未标记为封禁的 Media 用户。

        仅执行查询，不在外部媒体服务器禁用成功前修改本地状态。

        Returns:
            Sequence[MediaUser]: 过期且未被封禁的 Media 用户列表
        """
        stmt = select(MediaUser).where(
            MediaUser.expires_at < utc_now(),
            MediaUser.is_banned.is_(False),
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def find_auto_renew_candidates(
        self, deadline: datetime
    ) -> Sequence[MediaUser]:
        """查找已到达截止时间且满足自动续期前置条件的媒体账号列表

        若全局有效播放时长与全局积分续期均关闭，直接快速返回空列表；
        否则返回已开启自动续期、未处于过期封禁、所属服务器启用且已到达 ``deadline`` 的账号，
        由服务层加锁复核其具体准许的续期条件（时长保活或积分续期）。

        Args:
            deadline: 到期判定截止时间点（通常为当前时间 ``now``）

        Returns:
            待自动续期复核的媒体账号列表
        """
        watch_open = ConfigRepository.is_watch_time_enabled_from_cache()
        points_open = ConfigRepository.is_points_feature_enabled_from_cache(
            ConfigRepository.KEY_ENABLE_POINTS_RENEW
        )
        if not watch_open and not points_open:
            return []
        stmt = (
            select(MediaUser)
            .join(ServerInstance, MediaUser.server_id == ServerInstance.id)
            .where(
                MediaUser.auto_renew.is_(True),
                MediaUser.is_banned.is_(False),
                MediaUser.expires_at <= deadline,
                ServerInstance.is_enabled.is_(True),
            )
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def mark_banned(
        self, media_user: MediaUser, delete_at: datetime | None = None
    ) -> MediaUser:
        """将 Media 用户标记为已封禁，并设置待删除时间。

        宽限期从封禁时起算，停机期间到期的账号恢复后仍有完整的宽限期可以续期。

        Args:
            media_user (MediaUser): 需要标记封禁的 Media 用户对象
            delete_at (datetime | None): 自定义待删除时间，默认为当前时间 + 宽限天数

        Returns:
            MediaUser: 更新后的 Media 用户对象
        """
        media_user.is_banned = True
        media_user.grace_delete_reminder_sent = False
        if delete_at is not None:
            media_user.delete_at = delete_at
        else:
            grace_days = (await ConfigRepository(self.session).get_policy_config())[
                "account_delete_grace_days"
            ]
            media_user.delete_at = max(media_user.expires_at, utc_now()) + timedelta(
                days=grace_days
            )
        await self.session.commit()
        await self.session.refresh(media_user)
        return media_user

    async def backfill_missing_delete_at(
        self, *, now: datetime | None = None, server_id: int | None = None
    ) -> int:
        """为已封禁但缺少待删除时间的历史记录补全 delete_at。

        Args:
            now: 可注入的当前时间（默认使用系统当前时间）。
            server_id: 可选仅筛选指定服务器实例 ID。

        Returns:
            int: 本次补全的记录数量
        """
        current_now = to_utc(now) if now is not None else utc_now()
        stmt = select(MediaUser).where(
            MediaUser.is_banned.is_(True),
            MediaUser.delete_at.is_(None),
            MediaUser.expires_at < current_now,
        )
        if server_id is not None:
            stmt = stmt.where(MediaUser.server_id == server_id)
        result = await self.session.execute(stmt)
        users = result.scalars().all()
        if not users:
            return 0
        grace_days = (await ConfigRepository(self.session).get_policy_config())[
            "account_delete_grace_days"
        ]
        for user in users:
            user.delete_at = current_now + timedelta(days=grace_days)
        await self.session.commit()
        return len(users)

    async def find_banned_with_delete_at(
        self, *, enabled_servers_only: bool = True
    ) -> Sequence[MediaUser]:
        """查询已封禁且已设置待删除时间的媒体账号列表。

        Args:
            enabled_servers_only: 是否仅返回所属服务器处于启用状态的账号（默认 ``True``，
                避免为已停用服务器重新挂载 ``grace_delete`` 任务）。

        Returns:
            满足条件的 ``MediaUser`` 序列。
        """
        stmt = select(MediaUser).where(
            MediaUser.is_banned.is_(True),
            MediaUser.delete_at.is_not(None),
        )
        if enabled_servers_only:
            stmt = stmt.join(
                ServerInstance, MediaUser.server_id == ServerInstance.id
            ).where(ServerInstance.is_enabled.is_(True))
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def list_account_pairs(
        self, *, server_id: int | None = None, user_id: int | None = None
    ) -> list[tuple[int, int]]:
        """按 ``(server_id, user_id)`` 稳定顺序返回媒体账号主键对列表。

        Args:
            server_id: 可选仅筛选指定服务器 ID。
            user_id: 可选仅筛选指定 Telegram 用户。

        Returns:
            ``(user_id, server_id)`` 整数元组列表。
        """
        stmt = select(MediaUser.id, MediaUser.server_id).order_by(
            MediaUser.server_id.asc(),
            MediaUser.id.asc(),
        )
        if server_id is not None:
            stmt = stmt.where(MediaUser.server_id == server_id)
        if user_id is not None:
            stmt = stmt.where(MediaUser.id == user_id)
        rows = (await self.session.execute(stmt)).all()
        return [(int(uid), int(sid)) for uid, sid in rows]

    async def find_ban(self) -> Sequence[MediaUser]:
        """查找所有已封禁且已到达待删除时间的 Media 用户。

        仅执行查询，必须先确认媒体服务器账户已删除或已不存在后再由调用方移除本地记录。

        Returns:
            Sequence[MediaUser]: 到达删除时间的被封禁 Media 用户列表
        """
        stmt = select(MediaUser).where(
            MediaUser.delete_at.is_not(None),
            MediaUser.delete_at <= utc_now(),
            MediaUser.is_banned.is_(True),
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def find_traffic_suspended(
        self, server_id: int | None = None
    ) -> Sequence[MediaUser]:
        """查询处于超流停用状态的媒体账号列表（可选按服务器过滤）

        Args:
            server_id: 目标服务器实例 ID；为 ``None`` 时查询全部服务器。

        Returns:
            满足 ``is_traffic_suspended == True`` 的 ``MediaUser`` 序列。
        """
        stmt = select(MediaUser).where(MediaUser.is_traffic_suspended.is_(True))
        if server_id is not None:
            stmt = stmt.where(MediaUser.server_id == server_id)
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def backfill_missing_billing_anchors(
        self, *, now: datetime | None = None, server_id: int | None = None
    ) -> int:
        """批量为缺少锚定基准或周期边界的存量媒体账号按现有到期日平滑回填

        Args:
            now: 可注入的当前时间
            server_id: 可选仅筛选指定服务器实例 ID

        Returns:
            int: 本次补全的媒体账号记录数量
        """
        stmt = select(MediaUser).where(
            or_(
                MediaUser.anchor_day.is_(None),
                MediaUser.cycle_started_at.is_(None),
                MediaUser.next_reset_at.is_(None),
            )
        )
        if server_id is not None:
            stmt = stmt.where(MediaUser.server_id == server_id)
        result = await self.session.execute(stmt)
        users = result.scalars().all()
        if not users:
            return 0

        current_now = to_utc(now) if now is not None else utc_now()
        for user in users:
            anchor_day, cycle_started_at, next_reset_at = backfill_billing_cycle(
                current_expires_at=user.expires_at,
                anchor_day=user.anchor_day,
                current_cycle_started_at=user.cycle_started_at,
                current_next_reset_at=user.next_reset_at,
                now=current_now,
            )
            user.anchor_day = anchor_day
            user.cycle_started_at = cycle_started_at
            user.next_reset_at = next_reset_at
        await self.session.commit()
        return len(users)

    async def extend_anchored_cycle(
        self,
        media_user: MediaUser,
        months: int,
        *,
        now: datetime | None = None,
    ) -> MediaUser:
        """按锚定自然月周期延长媒体账号有效期、清零本期保活时长并保留历史累计统计

        副作用：
        - 延长 ``expires_at``、解除 ``is_banned`` 并清空 ``delete_at``；
        - 清零本周期有效播放时长及亚秒余数（保留 ``total_watch_time_seconds``）；
        - 若发生过期重锚（``cycle.is_reset``）或本次跨过已到点重置边界，在非超流停用状态下同步清零
          本周期基础流量与 80%/100% 告警标志（保留 ``total_traffic_bytes``）；若仍处于未到点的
          超流停用状态，则保留既有待重置周期节点，避免把即将到来的自动重置推迟一整个自然月。

        Args:
            media_user: 需要续期的媒体账号对象
            months: 延长的有效自然月数（>= 1）
            now: 可注入的当前时间

        Returns:
            MediaUser: 更新后的媒体账号对象
        """
        effective_now = to_utc(now) if now is not None else utc_now()
        old_cycle_started_at = ensure_utc(media_user.cycle_started_at)
        old_next_reset_at = ensure_utc(media_user.next_reset_at)
        cycle = calculate_renewal_cycle(
            current_expires_at=media_user.expires_at,
            anchor_day=media_user.anchor_day,
            current_cycle_started_at=old_cycle_started_at,
            current_next_reset_at=old_next_reset_at,
            months=months,
            now=effective_now,
        )
        crossed_due_reset = (
            old_next_reset_at is not None
            and old_next_reset_at <= effective_now
            and cycle.next_reset_at > old_next_reset_at
        )
        preserve_pending_suspended_cycle = (
            bool(media_user.is_traffic_suspended)
            and old_next_reset_at is not None
            and old_next_reset_at > effective_now
        )
        media_user.anchor_day = cycle.anchor_day
        if preserve_pending_suspended_cycle:
            media_user.cycle_started_at = (
                old_cycle_started_at
                if old_cycle_started_at is not None
                else cycle.cycle_started_at
            )
            media_user.next_reset_at = old_next_reset_at
        else:
            media_user.cycle_started_at = cycle.cycle_started_at
            media_user.next_reset_at = cycle.next_reset_at
        media_user.expires_at = cycle.expires_at
        media_user.is_banned = False  # 续期时自动解封
        media_user.delete_at = None  # 清除删除时间
        media_user.grace_delete_reminder_sent = False
        # 仅重置本期保活计数、亚秒余数及首次达标提示标记，绝不清除历史累计总时长 total_watch_time_seconds
        media_user.cycle_watch_time_seconds = 0
        media_user.watch_time_remainder_ms = 0
        media_user.watch_time_milestone_notified = False
        if (
            cycle.is_reset or crossed_due_reset
        ) and not media_user.is_traffic_suspended:
            # 过期重锚或跨过已到点重置边界时清零本期流量、临时调额、流量包余额与预警标记（保留历史总流量）
            media_user.cycle_traffic_bytes = 0
            media_user.cycle_traffic_adjustment_bytes = 0
            media_user.traffic_pack_bytes = 0
            media_user.traffic_alert_80_sent = False
            media_user.traffic_alert_100_sent = False
        await self.session.commit()
        await self.session.refresh(media_user)
        return media_user

    async def set_auto_renew(self, media_user: MediaUser, enabled: bool) -> MediaUser:
        """持久化更新媒体账号的自动保活开关状态

        Args:
            media_user: 目标媒体账号对象
            enabled: 目标开关状态

        Returns:
            刷新后的 ``MediaUser`` 对象
        """
        media_user.auto_renew = enabled
        await self.session.commit()
        await self.session.refresh(media_user)
        return media_user

    async def extend_expiry(self, media_user: MediaUser, days: int) -> MediaUser:
        """延长 Media 用户的过期时间
        Args:
            media_user ( Media ): 需要延长过期时间的 Media 用户对象
            days (int): 延长的天数
        Returns:
            MediaUser: 更新后的 Media 用户对象
        """
        base_date = max(to_utc(media_user.expires_at), utc_now())
        media_user.expires_at = base_date + timedelta(days=days)
        media_user.is_banned = False  # 续期时自动解封
        media_user.delete_at = None  # 清除删除时间
        media_user.grace_delete_reminder_sent = False
        await self.session.commit()
        await self.session.refresh(media_user)
        return media_user
